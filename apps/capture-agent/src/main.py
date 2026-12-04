"""vivoo local agent entrypoint."""

import argparse
import json
import os
import shutil
from pathlib import Path

# The numeric library's idle threads spin for a fifth of a second after every
# piece of work unless told otherwise; at 15 frames a second they never stop,
# and a computer with eight threads sits at 100% doing nothing useful. Must be
# set before that library loads. (Measured on Windows with the packaged agent:
# 3.7 of 4 cores and 9 FPS without it, 1.9 cores and 12 FPS with it.)
os.environ.setdefault("KMP_BLOCKTIME", "0")

from config import load_config, write_example
from local.server import serve_local_agent
from runtime.relay import supervise
from runtime.supervisor import MultiCameraSupervisor


def configure_resources(resource_root: Path | None, config: object) -> None:
    """Prefer the binaries and pose model shipped with vivoo."""
    if resource_root is None:
        return
    bin_dir = resource_root / "bin"
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    bundled_model = resource_root / "models" / "yolo26n-pose.pt"
    if bundled_model.is_file():
        config.pose_model = str(bundled_model)


def run_self_test(resource_root: Path | None) -> int:
    """Validate the dependencies that must exist on a customer computer."""
    from config import AgentConfig

    config = AgentConfig()
    configure_resources(resource_root, config)
    checks = {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "pose_model": Path(config.pose_model).is_file(),
        "pose_runtime": False,
    }
    try:
        import numpy as np
        from inference.engine import GestureEngine
        from inference.yolo_pose import YoloPoseDetector

        # Exercise the exact production path (both inference passes, merging,
        # assessment and the gesture engine) so a broken bundle fails the build
        # instead of failing silently on a customer computer.
        detector = YoloPoseDetector(
            model_name=config.pose_model,
            device=config.pose_device,
            image_size=config.pose_image_size,
            person_confidence=config.pose_person_confidence,
            keypoint_confidence=config.pose_keypoint_confidence,
            far_zoom=True,
            engine_device={1: "cpu", 2: "gpu"}.get(config.pose_engine, "auto"),
            inference_threads=config.pose_inference_threads,
        )
        model = detector._load_model()
        # Which engine the bundle really runs: "openvino" (accelerated) or
        # "torch" (fallback, with the reason), on what and with how many threads.
        checks["pose_engine"] = detector.engine
        checks["pose_engine_device"] = detector.engine_device_name
        checks["pose_engine_threads"] = detector.engine_threads
        if detector.engine_error:
            checks["pose_engine_error"] = detector.engine_error
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        people = detector.detect(model, frame)
        pose_frame = detector._builder.build(people, frame, frame, 0.0)
        GestureEngine().update(pose_frame.persons, 0.0)
        checks["pose_runtime"] = True
    except Exception as error:  # pragma: no cover - reported by packaged smoke
        checks["error"] = str(error)
    checks.update(_self_test_video_paths(locals().get("detector")))
    checks.update(_self_test_health())
    checks.update(_self_test_load(config))
    print(json.dumps(checks))
    required = ("ffmpeg", "ffprobe", "pose_model", "pose_runtime", "live_feed")
    return 0 if all(checks.get(name) is True for name in required) else 1


def _self_test_video_paths(detector: object | None) -> dict[str, object]:
    """Run the bundled FFmpeg through the live-feed and second-look commands.

    They use options a different FFmpeg build could reject; a detector without
    frames is the one failure a customer must never be the first to see.
    """
    import os
    import subprocess
    import tempfile
    import threading
    import time

    checks: dict[str, object] = {"live_feed": False}
    try:
        from camera.frames import stream_timed_frames

        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / "clip.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:d=8:r=25",
                    "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", "25", "-pix_fmt", "yuv420p", str(clip),
                ],
                check=True, capture_output=True, timeout=120,
            )
            stop = threading.Event()
            frames = 0
            for _frame, filmed_at in stream_timed_frames(str(clip), stop, width=320, height=180, fps=5, realtime=True):
                frames += filmed_at is not None
                if frames >= 5:
                    stop.set()
            checks["live_feed"] = frames >= 5
            checks["live_feed_frames"] = frames
            if detector is None:
                return checks
            from inference.monitor import GestureMonitor
            from inference.second_look import AFTER_SECONDS, Doubt, SecondLook

            segments_dir = Path(folder) / "segments"
            segments_dir.mkdir()
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-i", str(clip), "-c", "copy", "-f", "segment",
                    "-segment_time", "2", "-reset_timestamps", "1", "-segment_format", "mpegts",
                    str(segments_dir / "segment-%06d.ts"),
                ],
                check=True, capture_output=True, timeout=120,
            )
            segments = sorted(segments_dir.glob("segment-*.ts"))
            now = time.time()
            for index, segment in enumerate(segments):
                finished = now - 2.0 * (len(segments) - 2 - index)
                os.utime(segment, (finished, finished))
            rules = GestureMonitor(detector, lambda *_: None, lambda *_: None)  # type: ignore[arg-type]
            look = SecondLook(detector, lambda: segments, rules.fresh_rules, lambda *_: None, segment_seconds=2.0)
            look.examine(Doubt((0.5, 0.5), 0.3, now - AFTER_SECONDS - 0.5))
            checks["second_look"] = look.examined == 1 and not look.last_error
    except Exception as error:  # pragma: no cover - reported by packaged smoke
        checks["video_error"] = str(error)[:200]
    return checks


def _self_test_load(config: object) -> dict[str, object]:
    """Processor the detector takes at the live pace, old set-up against the new one (informative).

    A detector that answers but takes the whole computer is a failure nobody
    sees until a club's PC falls behind; the build prints the figure.
    """
    import time

    try:
        import numpy as np
        import torch
        from inference.yolo_pose import YoloPoseDetector

        frame = np.random.default_rng(7).integers(0, 255, (720, 1280, 3), dtype=np.uint8)

        def detector_with(engine_device: str, threads: int, helper: int) -> tuple[object, object]:
            detector = YoloPoseDetector(
                model_name=config.pose_model, device=config.pose_device, image_size=config.pose_image_size,
                near_image_size=config.pose_near_image_size or 480, person_confidence=config.pose_person_confidence,
                keypoint_confidence=config.pose_keypoint_confidence, far_zoom=True,
                engine_device=engine_device, inference_threads=threads, torch_threads=helper,
            )
            return detector, detector._load_model()

        def measure(detector: object, model: object, frames: int = 75, pace: float = 1 / 15) -> dict[str, object]:
            for _ in range(5):
                detector.detect(model, frame)
            cpu_start, started, busy = time.process_time(), time.perf_counter(), 0.0
            due = started
            for _ in range(frames):
                before = time.perf_counter()
                detector.detect(model, frame)
                busy += time.perf_counter() - before
                due += pace
                wait = due - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
            wall, cpu = time.perf_counter() - started, time.process_time() - cpu_start
            # What the idle threads burn in the second after the last frame.
            idle_start = time.process_time()
            time.sleep(1.0)
            return {
                "device": detector.engine_device_name, "threads": detector.engine_threads, "helper_threads": torch.get_num_threads(),
                "ms": round(1000 * busy / frames, 1), "cpu_ms": round(1000 * cpu / frames, 1),
                "cores": round(cpu / wall, 2), "fps": round(frames / wall, 1), "idle_cpu_ms": round(1000 * (time.process_time() - idle_start)),
            }

        load: dict[str, object] = {"cpu_count": os.cpu_count(), "wait_policy": os.environ.get("KMP_BLOCKTIME") or os.environ.get("OMP_WAIT_POLICY") or "default"}
        old, old_model = detector_with("auto", 0, 0)
        load["as_0_9_18"] = measure(old, old_model)
        torch.set_num_threads(1)
        load["one_helper_thread"] = measure(old, old_model)
        new, new_model = detector_with({1: "cpu", 2: "gpu"}.get(config.pose_engine, "auto"), config.pose_inference_threads, 1)
        load["as_shipped"] = measure(new, new_model)
        return {"load": load}
    except Exception as error:  # pragma: no cover - reported by packaged smoke
        return {"load_error": str(error)[:200]}


def _self_test_health() -> dict[str, object]:
    """What the health report can measure on this computer (informative)."""
    import tempfile
    import time

    try:
        from runtime.health import HealthMonitor

        with tempfile.TemporaryDirectory() as folder:
            monitor = HealthMonitor(Path(folder))
            monitor.tick()
            time.sleep(0.3)
            monitor.tick()
            report = monitor.snapshot()
        from runtime.health import windows_probe

        # Who uses the processor, how fast it really runs, how hot it is (Windows only).
        probe = windows_probe(int(report.get("cpu_cores") or 1))
        return {"health": {key: report.get(key) for key in (
            "cpu_model", "cpu_cores", "cpu_percent", "memory_percent", "memory_gb", "system_uptime_seconds",
        )}, "health_probe": probe}
    except Exception as error:  # pragma: no cover - reported by packaged smoke
        return {"health_error": str(error)[:200]}


def main() -> None:
    parser = argparse.ArgumentParser(description="vivoo local camera agent")
    parser.add_argument("--config", type=Path, default=Path.home() / ".courtvision" / "agent.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8781)
    parser.add_argument("--init", action="store_true", help="create a protected empty configuration")
    parser.add_argument("--resources", type=Path, help="directory containing bundled binaries and models")
    parser.add_argument("--cloud-api-url")
    parser.add_argument("--storage-dir")
    parser.add_argument("--relay-rtsp-url")
    parser.add_argument("--relay-supervisor", action="store_true")
    parser.add_argument("--relay-binary", type=Path)
    parser.add_argument("--relay-config", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        raise SystemExit(run_self_test(args.resources))
    if args.init:
        write_example(
            args.config,
            cloud_api_url=args.cloud_api_url,
            storage_dir=args.storage_dir,
            relay_rtsp_url=args.relay_rtsp_url,
        )
        print(f"Configuración creada en {args.config}")
        return
    if not args.config.exists():
        parser.error(f"No existe {args.config}. Ejecutá con --init para crearla.")
    if args.relay_supervisor:
        if not args.relay_binary or not args.relay_config:
            parser.error("--relay-supervisor requiere --relay-binary y --relay-config")
        raise SystemExit(supervise(args.config, args.relay_binary, args.relay_config))
    config = load_config(args.config)
    configure_resources(args.resources, config)
    runtime = MultiCameraSupervisor(args.config, config)
    server = serve_local_agent(runtime, args.host, args.port)
    print(f"Agente local vivoo activo en http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
        server.server_close()


if __name__ == "__main__":
    main()
