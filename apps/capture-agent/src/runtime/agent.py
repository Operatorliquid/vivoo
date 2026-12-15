from __future__ import annotations

import inspect
import json
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from camera.recorder import LocalRecorder
from camera.rtsp import RtspProbe
from client.api_client import AgentApiClient, AgentApiError
from config import DETECTOR_SETTINGS, AgentConfig, apply_detector_settings, normalize_roi, save_config
from inference.events import NormalizedCaptureEvent, gesture_event, manual_event
from inference.monitor import GestureMonitor
from inference.samples import SampleRecorder
from inference.second_look import SecondLook
from inference.yolo_pose import YoloPoseDetector
from local.live_frames import LiveFrames
from local.outbox import EventOutbox
from local.state import StateStore
from runtime.health import HealthMonitor
from runtime.progressive import ProgressiveRecording
from runtime.replays import LocalReplays


AGENT_VERSION = "0.9.22"
# Folder mark: the server confirmed it has this whole match.
UPLOADED_MARK = ".uploaded"
# How long a finished match waits for a highlight being cut from it (a copy takes seconds).
LATE_CLIP_SECONDS = 300.0
# The keeper reports when the main cycle has been silent this many heartbeats.
HEARTBEAT_KEEPER_FACTOR = 1.5

# Below this rate a one-second gesture can fall between analysed frames.
DETECTOR_MIN_FPS = 2.5
# How long the main stream may stay that slow before the detector moves to the
# camera's light secondary stream (the recording always keeps the main one).
DETECTOR_SLOW_SECONDS = 15.0
# Highlights keep the 30 s before the gesture and some seconds after it, so
# the raised arms are clearly visible (and false positives easy to spot).
HIGHLIGHT_BEFORE_SECONDS = 30
HIGHLIGHT_AFTER_SECONDS = 8
# A highlight that follows another closely starts where the previous one ended
# (no footage shown twice), but never with less than this before the gesture.
MIN_HIGHLIGHT_BEFORE_SECONDS = 5
# Reconnections on the secondary stream before giving up on it for the camera.
DETECTOR_SUBSTREAM_FAILURES = 3


class LocalAgentRuntime:
    def __init__(self, config_path: Path, config: AgentConfig) -> None:
        self.config_path = config_path
        self.config = config
        self.state = StateStore(config.resolved_storage_dir / "agent-state.json")
        self.outbox = EventOutbox(config.resolved_storage_dir / "agent-events.sqlite3")
        self.probe = RtspProbe()
        self.recorder = LocalRecorder(config.resolved_storage_dir)
        self.replays = LocalReplays(config.resolved_storage_dir)
        self.progressive = ProgressiveRecording(config.resolved_storage_dir)
        self.api = AgentApiClient(config.cloud_api_url, config.agent_token) if config.agent_token else None
        self.live_frames = LiveFrames()
        self.gesture_monitor = self._build_gesture_monitor()
        self._stop = threading.Event()
        self._consecutive_probe_failures = 0
        self._recording_lock = threading.RLock()
        self._event_lock = threading.Lock()
        self._outbox_flush_lock = threading.Lock()
        self._media_flush_lock = threading.Lock()
        self._detector_choice_path = config.resolved_storage_dir / "detector-stream.json"
        self._detector_choices = self._load_detector_choices()
        self._detector_slow_since: float | None = None
        self.highlight_after_seconds = HIGHLIGHT_AFTER_SECONDS
        self._recording_failures = 0
        self._recording_failures_session = ""
        self._recording_direct = False
        self._substream_failures = 0
        self.health = HealthMonitor(
            config.resolved_storage_dir,
            camera_address=self._camera_address,
            latest_segment=self._latest_finished_segment,
        )
        self._near_misses: list[dict[str, object]] = []
        self._near_miss_count = 0
        # Matches whose whole file is being built in the background.
        self._finishing: set[str] = set()
        self._finishing_lock = threading.Lock()
        # Matches whose waiting second looks are being finished on their own
        # recording: their segments stay on disk meanwhile.
        self._looking: set[str] = set()
        # Highlights being cut from a match that already ended, by match. Its
        # recording must stay on disk until every one of them is done.
        self._late_clips: dict[str, list[threading.Thread]] = {}
        # The match that just ended: a gesture confirmed after its end is still its highlight.
        self._previous_match: dict[str, object] | None = None
        # Where each match's latest highlight ends, so the next one starts there.
        self._highlight_end: dict[str, datetime] = {}
        self._highlight_lock = threading.Lock()
        self._last_heartbeat_try = 0.0
        self._last_heartbeat_status = ""
        self._sample_lock = threading.Lock()

    def _camera_address(self) -> tuple[str, int] | None:
        camera = self.config.camera
        return (camera.host, int(camera.rtsp_port)) if camera.host else None

    def _latest_finished_segment(self) -> Path | None:
        """Newest recording segment FFmpeg has already closed (the last one is still open)."""
        if not self.recorder.running:
            return None
        segments = self.recorder.segment_files()
        return segments[-2] if len(segments) >= 2 else None

    def _health_report(self) -> dict[str, object]:
        report = self.health.snapshot()
        feed = getattr(self.gesture_monitor.detector, "feed", None)
        if feed is not None and self.gesture_monitor.running:
            report["detector_feed"] = feed.take_stats()
        second_look = getattr(self.gesture_monitor, "second_look", None)
        if second_look is not None:
            report["second_look"] = second_look.stats()
        detector = self.gesture_monitor.detector
        snapshot = self.state.snapshot()
        report["detector"] = {
            "engine": getattr(detector, "engine", None),
            "device": getattr(detector, "engine_device_name", None),
            "threads": getattr(detector, "engine_threads", None),
            "helper_threads": getattr(detector, "helper_threads", None),
            "target_fps": getattr(detector, "decode_fps", None),
            "fps": snapshot.get("gesture_inference_fps"),
            "inference_ms": snapshot.get("gesture_inference_ms"),
        }
        fresh = self.gesture_monitor.take_near_misses()
        self._near_miss_count += len(fresh)
        self._near_misses = (self._near_misses + fresh)[-8:]
        report["near_miss_count"] = self._near_miss_count
        report["near_misses"] = list(self._near_misses)
        return report

    def _build_gesture_monitor(self) -> GestureMonitor:
        roi = normalize_roi(self.config.pose_roi)
        monitor = GestureMonitor(
            detector=YoloPoseDetector(
                model_name=self.config.pose_model,
                device=self.config.pose_device,
                image_size=self.config.pose_image_size,
                person_confidence=self.config.pose_person_confidence,
                keypoint_confidence=self.config.pose_keypoint_confidence,
                rotation_degrees=self.config.pose_rotation_degrees,
                roi=tuple(roi),
                min_person_height_ratio=self.config.pose_min_person_height_ratio,
                min_wrist_spread_ratio=self.config.pose_min_wrist_spread_ratio,
                far_zoom=self.config.pose_far_zoom,
                far_zone=tuple(self.config.pose_far_zone) if self.config.pose_far_zone else None,
                near_image_size=self.config.pose_near_image_size,
                shoulder_confidence_factor=self.config.pose_shoulder_confidence_factor,
                max_arm_asymmetry_ratio=self.config.pose_max_arm_asymmetry_ratio,
                min_wrist_height_ratio=self.config.pose_min_wrist_height_ratio,
                open_bent_height_ratio=self.config.pose_open_bent_height_ratio,
                open_bent_spread_ratio=self.config.pose_open_bent_spread_ratio,
                open_high_spread_ratio=self.config.pose_open_high_spread_ratio,
                engine_device={1: "cpu", 2: "gpu"}.get(self.config.pose_engine, "auto"),
                inference_threads=self.config.pose_inference_threads,
            ),
            on_gesture=self._handle_gesture,
            on_status=self._gesture_status,
            on_observation=self._gesture_observation,
            hold_seconds=self.config.gesture_hold_seconds,
            cooldown_seconds=self.config.gesture_cooldown_seconds,
            release_seconds=self.config.gesture_release_seconds,
            minimum_wrist_lift_ratio=self.config.gesture_min_wrist_lift_ratio,
            minimum_local_motion=self.config.gesture_min_local_motion,
            max_positive_gap_seconds=self.config.gesture_max_gap_seconds,
            minimum_positive_ratio=self.config.gesture_min_positive_ratio,
            merge_window_seconds=self.config.gesture_merge_window_seconds,
            open_hold_seconds=self.config.gesture_open_hold_seconds,
            second_look_hold_seconds=self.config.second_look_hold_seconds,
            repeat_seconds=self.config.gesture_repeat_seconds,
            second_look_open_hold_seconds=self.config.second_look_open_hold_seconds,
        )
        # The live view during a match is fed by the frames the detector decodes.
        monitor.detector.frame_tap = self.live_frames.publish
        if self.config.gesture_second_look and self.config.pose_rotation_degrees == 0:
            detector = monitor.detector

            def camera_fps() -> float:
                feed = getattr(detector, "feed", None)
                return 1.0 / feed.interval if feed is not None and feed.interval > 0 else 25.0

            monitor.attach_second_look(SecondLook(
                detector, self.recorder.segment_files, monitor.fresh_rules, monitor.confirm,
                segment_seconds=float(self.recorder.SEGMENT_SECONDS), camera_fps=camera_fps,
            ))
        if self.config.gesture_samples:
            monitor.attach_samples(SampleRecorder(self._keep_gesture_sample))
        return monitor

    # -- training examples (skeletons, no pictures) --------------------------------

    SAMPLE_SPOOL_BYTES = 3_000_000
    SAMPLES_PER_REQUEST = 8

    def _sample_spool(self) -> Path:
        return self.config.resolved_storage_dir / "gesture-samples.jsonl"

    def _keep_gesture_sample(self, sample: dict[str, object]) -> None:
        """Write one example to disk; it is sent by the main cycle. Never raises."""
        try:
            detector = self.gesture_monitor.detector
            line = json.dumps({
                **sample,
                "session": str(self.state.snapshot().get("active_session_id") or "") or None,
                "app": AGENT_VERSION,
                "stream": "sub" if self._detector_on_substream() else "main",
                "target_fps": getattr(detector, "decode_fps", None),
                "holds": [self.config.gesture_hold_seconds, self.config.gesture_open_hold_seconds],
            }, separators=(",", ":"))
            spool = self._sample_spool()
            with self._sample_lock:
                if spool.exists() and spool.stat().st_size > self.SAMPLE_SPOOL_BYTES:
                    return      # the server has not taken them for a long while: stop piling up
                spool.parent.mkdir(parents=True, exist_ok=True)
                with spool.open("a", encoding="utf-8") as output:
                    output.write(line + "\n")
        except Exception:
            pass

    def flush_gesture_samples(self) -> int:
        """Send a few stored examples; they stay on disk until the server takes them."""
        spool = self._sample_spool()
        try:
            with self._sample_lock:
                if not spool.exists():
                    return 0
                lines = [line for line in spool.read_text(encoding="utf-8").splitlines() if line.strip()]
            batch: list[dict] = []
            for line in lines[: self.SAMPLES_PER_REQUEST]:
                try:
                    batch.append(json.loads(line))
                except ValueError:
                    batch.append({})          # a damaged line is dropped with its batch
            if not batch:
                return 0
            good = [item for item in batch if item.get("frames")]
            if good:
                self.api.send_gesture_samples(self.config.camera.camera_id, good)
            with self._sample_lock:
                # Examples written meanwhile were appended after the ones just sent.
                current = [line for line in spool.read_text(encoding="utf-8").splitlines() if line.strip()]
                rest = current[len(batch):]
                if rest:
                    spool.write_text("\n".join(rest) + "\n", encoding="utf-8")
                else:
                    spool.unlink(missing_ok=True)
            return len(good)
        except Exception:
            return 0    # no internet, an older server: they wait on disk

    def safe_status(self) -> dict[str, object]:
        return {
            "agent": {"camera_id": self.config.camera.camera_id, "version": AGENT_VERSION, "relay_active": bool(self.config.relay_rtsp_url)},
            "camera": {
                "field_id": self.config.camera.field_id,
                "field_name": self.config.camera.field_name,
                "host": self.config.camera.host,
                "rtsp_port": self.config.camera.rtsp_port,
                "stream_path": self.config.camera.stream_path,
            },
            "state": self.state.snapshot(),
        }

    def sync_cloud_config(self) -> None:
        if not self.api or not self.config.camera.camera_id:
            return
        try:
            payload = self.api.get_camera_config(self.config.camera.camera_id)
        except AgentApiError as error:
            self.state.update(last_error=str(error))
            return
        previous_session_id = self.state.snapshot().get("active_session_id")
        next_session_id = str(payload["active_session_id"]) if payload.get("active_session_id") else None
        if previous_session_id and previous_session_id != next_session_id and self.recorder.running:
            self.stop_recording()
        camera = self.config.camera
        config_changed = False
        for key in ("camera_id", "field_id", "field_name", "host", "rtsp_port", "username", "password", "stream_path", "detection_mode", "recording_enabled"):
            if key in payload and getattr(camera, key) != payload[key]:
                setattr(camera, key, payload[key])
                config_changed = True
        self.state.update(active_session_id=next_session_id)
        # Detector settings are managed from the cloud so they can be tuned
        # without visiting the club. Older servers do not send them.
        detector_changed = apply_detector_settings(self.config, payload.get("detector"))
        if config_changed or detector_changed:
            save_config(self.config_path, self.config)
        if detector_changed:
            self._restart_gesture_monitor()
        self.sync_recording()

    def check_camera(self) -> dict[str, object]:
        if not self.config.camera.host:
            self.state.mark_probe("offline", "Configurá la cámara local para comenzar")
            return self.safe_status()
        snapshot = self.state.snapshot()
        last_frame_at = snapshot.get("gesture_last_frame_at")
        fresh_detector_frame = False
        if last_frame_at:
            try:
                fresh_detector_frame = datetime.now(timezone.utc) - datetime.fromisoformat(str(last_frame_at)) < timedelta(seconds=8)
            except ValueError:
                fresh_detector_frame = False
        fresh_recording_segment = any(
            datetime.now(timezone.utc).timestamp() - path.stat().st_mtime < 15
            for path in self.recorder.segment_files()[-2:]
        )
        # Tapo cameras commonly allow only two RTSP readers. Recording and pose
        # detection already prove that frames are flowing, so opening a third
        # ffmpeg probe would report a false disconnect.
        if fresh_detector_frame or fresh_recording_segment:
            result = None
            self._consecutive_probe_failures = 0
            effective_status = "online"
            detail = "Imagen recibida por vivoo"
        else:
            result = self.probe.check(self.config.media_rtsp_url)
        if result is None:
            pass
        elif result.status == "online":
            self._consecutive_probe_failures = 0
            effective_status = "online"
            detail = "Señal estable a través del relay local" if self.config.relay_rtsp_url else result.detail
        else:
            self._consecutive_probe_failures += 1
            previous_status = self.state.snapshot().get("camera_status")
            if previous_status in {"online", "degraded"} and self._consecutive_probe_failures < 3:
                effective_status = "degraded"
                detail = f"Reconectando señal local ({self._consecutive_probe_failures}/3)"
            else:
                effective_status = result.status
                detail = result.detail
        self.state.mark_probe(effective_status, detail)
        self._probe_video_format()
        self._heartbeat(effective_status)
        self.sync_recording()
        return self.safe_status()

    def _probe_video_format(self) -> None:
        """Read codec and resolution from a recorded segment (no extra camera connection).

        Browsers cannot play H.265 everywhere, so the dashboard warns when the
        camera should be switched to H.264.
        """
        session_id = self.state.snapshot().get("recording_session_id")
        if not session_id or self.state.snapshot().get("video_format_session_id") == session_id:
            return
        segments = self.recorder.segment_files()
        if len(segments) < 2:
            return
        try:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height",
                    "-of", "default=noprint_wrappers=1", str(segments[-2]),
                ],
                capture_output=True, text=True, timeout=15, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        try:
            width, height = int(values.get("width", 0)), int(values.get("height", 0))
        except ValueError:
            width = height = 0
        self.state.update(
            video_format_session_id=session_id,
            video_codec=values.get("codec_name") or None,
            video_width=width or None,
            video_height=height or None,
        )

    def _safe_health_report(self) -> dict[str, object] | None:
        try:
            return self._health_report()
        except Exception:  # the report must never cost a heartbeat
            return None

    def watch_heartbeat(self) -> None:
        """Keep reporting even if the main cycle is busy.

        The platform shows "sin señal" when it stops hearing from this
        computer. A slow upload or a slow disk in the main cycle must never
        look like a dead camera: if the cycle has not reported for a while,
        this thread repeats the last known state.
        """
        while not self._stop.wait(5.0):
            try:
                self.keep_heartbeat()
            except Exception:  # the keeper itself must never die
                pass

    def keep_heartbeat(self) -> bool:
        """Report again if the main cycle has been silent for too long."""
        limit = max(10, self.config.heartbeat_seconds) * HEARTBEAT_KEEPER_FACTOR
        if not self._last_heartbeat_status or time.monotonic() - self._last_heartbeat_try < limit:
            return False
        self._heartbeat(self._last_heartbeat_status)
        return True

    def _heartbeat(self, status: str) -> None:
        self._last_heartbeat_try = time.monotonic()
        self._last_heartbeat_status = status
        if self.api is None:
            self.state.update(last_error="Falta vincular el agente con la plataforma cloud")
            return
        try:
            snapshot = self.state.snapshot()
            recording_session_id = snapshot.get("recording_session_id") if self.recorder.running else None
            self.api.heartbeat(
                self.config.camera.camera_id,
                status,
                datetime.now(timezone.utc),
                AGENT_VERSION,
                UUID(str(recording_session_id)) if recording_session_id else None,
                str(snapshot.get("gesture_detector_status") or "idle"),
                float(snapshot.get("gesture_inference_fps") or 0.0),
                str(snapshot["gesture_last_frame_at"]) if snapshot.get("gesture_last_frame_at") else None,
                # A match without a running recorder is reported with the cause.
                (
                    str(snapshot.get("last_error") or "") or self.recorder.last_error() or "Grabador detenido"
                ) if snapshot.get("active_session_id") and not self.recorder.running else None,
                diagnostics={
                    "recorder_running": self.recorder.running,
                    "recording_source": "direct" if self._recording_direct else "relay",
                    "recorder_restarts": self._recording_failures,
                    "pending_uploads": self.outbox.pending_media_count(),
                    "recovered_recordings": int(snapshot.get("recovered_recordings") or 0),
                    "progressive_chunks": (
                        self.progressive.progress(str(recording_session_id))["next_index"]
                        if recording_session_id else 0
                    ),
                    "detector_stream": "sub" if self._detector_on_substream() else "main",
                    "detector_engine": getattr(self.gesture_monitor.detector, "engine", None),
                    "detector_engine_error": getattr(self.gesture_monitor.detector, "engine_error", None),
                    "last_error": str(snapshot.get("last_error") or "")[:240] or None,
                    "recorder_log": (self.recorder.last_error() or None) if hasattr(self.recorder, "last_error") else None,
                },
                health=self._safe_health_report(),
            )
            self.state.update(last_heartbeat_at=datetime.now(timezone.utc).isoformat(), last_error=None)
        except AgentApiError as error:
            self.state.update(last_error=str(error))

    def sync_recording(self) -> None:
        with self._recording_lock:
            snapshot = self.state.snapshot()
            active_session_id = snapshot.get("active_session_id")
            current_session_id = snapshot.get("recording_session_id")
            if current_session_id and current_session_id != active_session_id:
                # The match ended (or another one started). Even if FFmpeg died
                # earlier, what was recorded is assembled and uploaded: a match
                # is never abandoned on disk.
                self.stop_recording()
                current_session_id = None
            if active_session_id and self.recorder.running and not getattr(self.recorder, "healthy", True):
                self._note_recorder_failure()
                try:
                    self.recorder.restart(self._recording_url())
                    self.state.update(recording=True, last_error=None)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    self.state.update(recording=False, last_error=f"Reconectando grabación: {error}")
            elif active_session_id and not self.recorder.running and self.config.camera.host:
                if getattr(self.recorder, "session_id", None) == active_session_id:
                    # FFmpeg exited mid-match: count it and reconnect at once.
                    self._note_recorder_failure()
                self.start_recording()
            elif not active_session_id and self.recorder.running:
                self.stop_recording()

    def start_recording(self) -> None:
        with self._recording_lock:
            if self.recorder.running:
                self.state.update(recording=True)
                return
            try:
                session_id = self.state.snapshot().get("active_session_id")
                if not session_id:
                    raise ValueError("No hay un partido activo para grabar")
                if self._recording_failures_session != str(session_id):
                    self._recording_failures_session = str(session_id)
                    self._recording_failures = 0
                    self._recording_direct = False
                self.recorder.start(
                    self._recording_url(),
                    str(session_id),
                    preserve_full_recording=True,
                    rotation_degrees=self.config.pose_rotation_degrees,
                )
                self.state.update(recording_session_id=session_id)
                self.state.update(recording=True, last_error=None)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self.state.update(recording=False, last_error=f"No se pudo iniciar la grabación: {error}")

    # -- End of a match ---------------------------------------------------------
    # The next match must be recording within seconds, so nothing slow happens
    # here: FFmpeg is stopped, the last minute goes up as one more chunk and the
    # server is told the match is complete (it joins the chunks). The recorded
    # segments stay on disk until the server confirms it has the whole match.
    # Only if the chunks could not be used is the whole file built, on a
    # background thread and at low priority.

    def _match_dir(self, session_id: str) -> Path:
        return self.config.resolved_storage_dir / "recordings" / f"session-{session_id}"

    def _match_segments(self, session_id: str) -> list[Path]:
        segments_dir = self._match_dir(session_id) / "segments"
        if not segments_dir.is_dir():
            return []
        return sorted(
            (path for path in segments_dir.glob("segment-*.ts") if path.is_file() and path.stat().st_size > 0),
            key=lambda path: path.name,
        )

    def stop_recording(self) -> None:
        if not hasattr(self.recorder, "detach"):
            self._stop_recording_whole()
            return
        queued = False
        with self._recording_lock:
            recording_session_id = self.state.snapshot().get("recording_session_id")
            rotation = int(getattr(self.recorder, "rotation_degrees", 0) or 0) if getattr(
                self.recorder, "session_id", None,
            ) else self.config.pose_rotation_degrees
            try:
                self.recorder.detach()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                # What reached the disk is still sent below.
                self.state.update(last_error=f"Deteniendo la grabación: {error}")
            self.state.update(recording=False, recording_session_id=None)
            doubts: list[object] = []
            if recording_session_id:
                # Doubts the second look had not reached belong to this match:
                # they are looked at on its recording, in the background.
                self._previous_match = {
                    "session_id": str(recording_session_id), "rotation": rotation, "ended_at": datetime.now(timezone.utc),
                }
                take = getattr(self.gesture_monitor, "take_pending_looks", None)
                doubts = take() if take is not None else []
                if doubts:
                    self._looking.add(str(recording_session_id))
            # First the new match (every second of it counts), then the old one.
            next_session_id = self.state.snapshot().get("active_session_id")
            if next_session_id and next_session_id != recording_session_id and self.config.camera.host:
                self.start_recording()
            if recording_session_id:
                queued = self._finish_match(str(recording_session_id), rotation) == "queued"
        if queued:
            threading.Thread(target=self.flush_media_outbox, name="recording-upload", daemon=True).start()
        if recording_session_id and doubts:
            threading.Thread(
                target=self._finish_looks, args=(str(recording_session_id), doubts), name="second-look-tail", daemon=True,
            ).start()

    def _finish_looks(self, session_id: str, doubts: list[object]) -> None:
        """Second looks a match left waiting, done on its own recording while the next match plays."""
        monitor = self.gesture_monitor
        main = getattr(monitor, "second_look", None)

        def segments() -> list[Path]:
            return sorted(self._match_segments(session_id), key=lambda path: (path.stat().st_mtime_ns, path.name))

        try:
            look = SecondLook(
                monitor.detector, segments, monitor.fresh_rules, lambda *_: None,
                segment_seconds=float(self.recorder.SEGMENT_SECONDS),
                camera_fps=getattr(main, "camera_fps", lambda: 25.0), finished=True,
            )
            look.on_sample = getattr(main, "on_sample", None)
            for doubt in doubts:
                if self._stop.is_set():
                    break
                try:
                    confidence = look.examine(doubt)
                except Exception as error:  # a late look must never disturb the match being played
                    self.state.update(last_error=f"Segunda mirada del partido {session_id[:8]}: {str(error)[:120]}")
                    continue
                if main is not None:
                    main.examined += 1
                if confidence is not None:
                    if main is not None:
                        main.confirmed += 1
                    # The same rules as during the match decide whether it is a
                    # new highlight; its time sends it to the match that ended.
                    monitor.confirm(confidence, doubt.at)
        finally:
            # A confirmed gesture is cut from this recording by its own thread,
            # which has only just started: letting go now (and removing the
            # segments below) lost that highlight on a busy computer.
            for clip in self._late_clips.pop(session_id, []):
                clip.join(timeout=LATE_CLIP_SECONDS)
            self._looking.discard(session_id)
            match_dir = self._match_dir(session_id)
            if (match_dir / UPLOADED_MARK).exists():
                shutil.rmtree(match_dir, ignore_errors=True)     # the server had it already; it only waited for us

    def _finish_match(self, session_id: str, rotation: int) -> str:
        """Queue what completes ``session_id``: "queued", "building" or "" (nothing recorded).

        Quick by design: it runs between two matches.
        """
        segments = self._match_segments(session_id)
        progress = self.progressive.progress(session_id)
        if segments and not progress["disabled"] and not progress["finalized"]:
            self._queue_chunks(session_id, self.progressive.cut(
                session_id, segments, final=True, rotation_degrees=rotation,
            ))
        if self.progressive.active(session_id):
            self.outbox.enqueue_media(
                upload_id=f"recording_finalize:{session_id}",
                session_id=session_id,
                media_type="recording_finalize",
                content_type="application/json",
                local_source_path=self.progress_marker(session_id),
            )
            self.progressive.mark_finalized(session_id)
            self.state.update(queued_uploads=self.outbox.pending_media_count())
            return "queued"
        if not segments:
            return ""
        # The match cannot go up in chunks: build the whole file, away from here.
        self._build_whole_match(session_id, rotation)
        return "building"

    def _build_whole_match(self, session_id: str, rotation: int) -> None:
        with self._finishing_lock:
            if session_id in self._finishing:
                return
            self._finishing.add(session_id)
        threading.Thread(
            target=self._whole_match_worker, args=(session_id, rotation), name="recording-finisher", daemon=True,
        ).start()

    def _whole_match_worker(self, session_id: str, rotation: int) -> None:
        try:
            segments = self._match_segments(session_id)
            if not segments:
                return
            output_path = self.config.resolved_storage_dir / "recordings" / f"session-{session_id}.mp4"
            # Its own assembler: the live recorder may already be on the next match.
            assembler = LocalRecorder(
                self.config.resolved_storage_dir, runner=getattr(self.recorder, "runner", subprocess.run),
            )
            assembler.rotation_degrees = rotation
            assembler._assemble(segments, output_path, low_priority=True)
            if output_path.exists():
                if session_id not in self._looking:
                    shutil.rmtree(self._match_dir(session_id), ignore_errors=True)
                self._queue_recording_upload(output_path, session_id)
                self.flush_media_outbox()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            self.state.update(last_error=f"Armando el partido {session_id[:8]}: {error}")
        finally:
            with self._finishing_lock:
                self._finishing.discard(session_id)

    def _match_reached_the_server(self, session_id: str) -> None:
        """The server has the whole match: the recorded segments can go."""
        match_dir = self._match_dir(session_id)
        if not match_dir.is_dir():
            return
        try:
            (match_dir / UPLOADED_MARK).write_text("ok", encoding="utf-8")
        except OSError:
            pass
        if session_id in self._looking:
            return      # its last second looks still read the segments; they remove them when done
        shutil.rmtree(match_dir, ignore_errors=True)

    def _stop_recording_whole(self) -> None:
        """Recorders that cannot let go of a match: join it first (slow)."""
        upload_queued = False
        with self._recording_lock:
            recording_session_id = self.state.snapshot().get("recording_session_id")
            try:
                output_path = self._stop_recorder(recording_session_id)
                if output_path is None and recording_session_id:
                    # The recorder object lost its process (app restart); the
                    # segments on disk are still assembled and uploaded.
                    output_path = self._assemble_orphan(str(recording_session_id))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.state.update(recording=False, recording_session_id=None, last_error=f"No se pudo finalizar la grabación: {error}")
                return
            self.state.update(recording=False, recording_session_id=None)
            if recording_session_id and self._queue_finished_recording(output_path, str(recording_session_id)):
                upload_queued = True
                if output_path and output_path.exists():
                    self.state.update(last_replay_session_id=str(recording_session_id))
                self.prune_replays()
        if upload_queued:
            threading.Thread(
                target=self.flush_media_outbox,
                name="recording-upload",
                daemon=True,
            ).start()

    # -- Recording safety ----------------------------------------------------
    # The recording is the product: it is watched every 2 seconds, reconnected
    # at once, moved to a direct camera connection if the local relay keeps
    # failing, and whatever reached the disk is always assembled and uploaded,
    # also after a crash, an update or a power cut.

    RECORDER_WATCH_SECONDS = 2.0
    RELAY_FAILURES_BEFORE_DIRECT = 2

    def _recording_url(self) -> str:
        if self._recording_direct or not self.config.relay_rtsp_url.strip():
            return self.config.camera.rtsp_url
        return self.config.media_rtsp_url

    def _note_recorder_failure(self) -> None:
        self._recording_failures += 1
        if (
            not self._recording_direct
            and self.config.relay_rtsp_url.strip()
            and self._recording_failures >= self.RELAY_FAILURES_BEFORE_DIRECT
        ):
            self._recording_direct = True
            self.state.update(recording_source="direct")
        self.state.update(
            recorder_restarts=self._recording_failures,
            recorder_last_failure=self.recorder.last_error() if hasattr(self.recorder, "last_error") else "",
        )

    def watch_recording(self) -> None:
        """Keep the recorder alive between the slower background cycles."""
        while not self._stop.wait(self.RECORDER_WATCH_SECONDS):
            snapshot = self.state.snapshot()
            active = snapshot.get("active_session_id")
            current = snapshot.get("recording_session_id")
            needs_attention = (
                (active and not self.recorder.running)
                or (current and current != active)
                or (active and self.recorder.running and not getattr(self.recorder, "healthy", True))
            )
            if needs_attention:
                try:
                    self.sync_recording()
                except Exception as error:  # the watchdog itself must never die
                    self.state.update(last_error=f"Vigilancia de grabación: {error}")

    def _assemble_orphan(self, session_id: str) -> Path | None:
        session_root = self.config.resolved_storage_dir / "recordings" / f"session-{session_id}"
        segments_dir = session_root / "segments"
        if not segments_dir.is_dir():
            return None
        segments = sorted(
            (path for path in segments_dir.glob("segment-*.ts") if path.is_file() and path.stat().st_size > 0),
            key=lambda path: path.name,
        )
        if not segments:
            return None
        if self.progressive.active(session_id):
            # Part of this match is already on the server: send the rest.
            self._queue_chunks(session_id, self.progressive.cut(
                session_id, segments, final=True, rotation_degrees=self.config.pose_rotation_degrees,
            ))
        output_path = self.config.resolved_storage_dir / "recordings" / f"session-{session_id}.mp4"
        previous_rotation = self.recorder.rotation_degrees
        if not self.recorder.running:
            self.recorder.rotation_degrees = self.config.pose_rotation_degrees
        try:
            self.recorder._assemble(segments, output_path)
        finally:
            self.recorder.rotation_degrees = previous_rotation
        if output_path.exists():
            shutil.rmtree(session_root, ignore_errors=True)
        return output_path

    def recover_orphaned_recordings(self) -> int:
        """Assemble and queue matches left on disk by a crash, update or power cut."""
        recordings = self.config.resolved_storage_dir / "recordings"
        if not recordings.is_dir():
            return 0
        recovered = 0
        with self._recording_lock:
            active = str(self.state.snapshot().get("active_session_id") or "")
            in_use = {str(getattr(self.recorder, "session_id", "") or ""), active}
            queued = {str(item.get("upload_id")) for item in self.outbox.pending_media()}
            with self._finishing_lock:
                in_use |= set(self._finishing)
            in_use |= set(self._looking)
            for session_root in sorted(recordings.glob("session-*")):
                if not session_root.is_dir():
                    continue
                session_id = session_root.name.removeprefix("session-")
                if session_id in in_use:
                    continue
                if (session_root / UPLOADED_MARK).exists():
                    shutil.rmtree(session_root, ignore_errors=True)  # the server already has it
                    continue
                if f"recording:{session_id}" in queued or f"recording_finalize:{session_id}" in queued:
                    continue  # on its way up; its segments stay until the server confirms
                try:
                    UUID(session_id)
                    if not hasattr(self.recorder, "detach"):
                        output = self._assemble_orphan(session_id)
                        if self._queue_finished_recording(output, session_id):
                            recovered += 1
                    elif self._finish_match(session_id, self.config.pose_rotation_degrees):
                        recovered += 1
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    self.state.update(last_error=f"Recuperando partido {session_id[:8]}: {error}")
                    continue
        if recovered:
            self.state.update(recovered_recordings=recovered)
            threading.Thread(target=self.flush_media_outbox, name="recovered-upload", daemon=True).start()
        return recovered

    def prune_replays(self) -> None:
        try:
            pending = [Path(str(item["local_source_path"])) for item in self.outbox.pending_media()]
            self.replays.prune(protected=pending)
        except OSError as error:
            self.state.update(last_error=f"Limpieza de repeticiones: {error}")

    # -- Progressive upload ----------------------------------------------------
    # The match goes up in one-minute chunks while it is played (see
    # runtime/progressive.py); the end of the match only sends the last one.

    PROGRESSIVE_CUT_SECONDS = 30.0
    FINALIZE_ATTEMPTS_BEFORE_WHOLE_UPLOAD = 5

    def _stop_recorder(self, session_id: object) -> Path | None:
        stop = self.recorder.stop
        try:
            accepts_hook = "before_cleanup" in inspect.signature(stop).parameters
        except (TypeError, ValueError):
            accepts_hook = False
        if not session_id or not accepts_hook:
            return stop()
        rotation = getattr(self.recorder, "rotation_degrees", 0)

        def send_the_rest(segments: list[Path]) -> None:
            if self.progressive.progress(str(session_id))["disabled"]:
                return
            self._queue_chunks(str(session_id), self.progressive.cut(
                str(session_id), segments, final=True, rotation_degrees=rotation,
            ))

        return stop(before_cleanup=send_the_rest)

    def _queue_chunks(self, session_id: str, chunks: list[tuple[int, Path]]) -> None:
        for index, path in chunks:
            self.outbox.enqueue_media(
                upload_id=f"recording_chunk:{session_id}:{index}",
                session_id=session_id,
                media_type="recording_chunk",
                content_type="video/mp2t",
                local_source_path=path,
            )
        if chunks:
            self.state.update(queued_uploads=self.outbox.pending_media_count())

    def _queue_finished_recording(self, output_path: Path | None, session_id: str) -> bool:
        """Queue what completes the match on the server; True if anything was queued."""
        if self.progressive.active(session_id):
            local = output_path if output_path and output_path.exists() else self.progress_marker(session_id)
            self.outbox.enqueue_media(
                upload_id=f"recording_finalize:{session_id}",
                session_id=session_id,
                media_type="recording_finalize",
                content_type="application/json",
                local_source_path=local,
            )
            self.progressive.mark_finalized(session_id)
            self.state.update(queued_uploads=self.outbox.pending_media_count())
            return True
        if output_path and output_path.exists():
            self._queue_recording_upload(output_path, session_id)
            return True
        return False

    def progress_marker(self, session_id: str) -> Path:
        return self.progressive.session_dir(session_id) / "progress.json"

    def cut_progressive_chunks(self) -> int:
        with self._recording_lock:
            session_id = getattr(self.recorder, "session_id", None)
            if not session_id or not self.recorder.running or not hasattr(self.recorder, "segment_files"):
                return 0
            chunks = self.progressive.cut(
                str(session_id), self.recorder.segment_files(), final=False,
                rotation_degrees=getattr(self.recorder, "rotation_degrees", 0),
            )
            self._queue_chunks(str(session_id), chunks)
        return len(chunks)

    def watch_progressive_upload(self) -> None:
        while not self._stop.wait(self.PROGRESSIVE_CUT_SECONDS):
            try:
                if self.cut_progressive_chunks():
                    self.flush_media_outbox()
            except Exception as error:  # never stops: worst case the match goes up whole
                self.state.update(last_error=f"Subida progresiva: {error}")

    def _finalize_progressive(self, item: dict) -> None:
        session_id = str(item["session_id"])
        progress = self.progressive.progress(session_id)
        try:
            self.api.finalize_progressive_recording(
                UUID(session_id), progress["next_index"], progress["rotation_degrees"],
            )
        except AgentApiError as error:
            local = Path(str(item["local_source_path"]))
            giving_up = (
                str(error).startswith("409")
                and int(item.get("attempts") or 0) + 1 >= self.FINALIZE_ATTEMPTS_BEFORE_WHOLE_UPLOAD
            )
            if giving_up and local.suffix == ".mp4" and local.is_file():
                # The server is missing chunks it will never get: upload the
                # whole match instead, as before.
                self._queue_recording_upload(local, session_id)
                self.outbox.mark_media_sent(str(item["upload_id"]))
                self.progressive.remove(session_id)
                return
            if giving_up and self._match_segments(session_id):
                # Same, from the segments still on disk: the whole file is
                # built in the background and uploaded.
                self.outbox.mark_media_sent(str(item["upload_id"]))
                self.progressive.remove(session_id)
                self._build_whole_match(session_id, progress["rotation_degrees"])
                return
            raise
        self.outbox.mark_media_sent(str(item["upload_id"]))
        self.progressive.remove(session_id)
        self._match_reached_the_server(session_id)

    def _queue_recording_upload(self, recording_path: Path, session_id: object) -> None:
        if not session_id:
            return
        self.outbox.enqueue_media(
            upload_id=f"recording:{session_id}",
            session_id=str(session_id),
            media_type="recording",
            content_type="video/mp4",
            local_source_path=recording_path,
        )
        self.state.update(queued_uploads=self.outbox.pending_media_count())

    def flush_media_outbox(self) -> bool:
        if not self._media_flush_lock.acquire(blocking=False):
            return False
        try:
            return self._flush_media_outbox()
        finally:
            self._media_flush_lock.release()

    def _flush_media_outbox(self) -> bool:
        if not self.api:
            self.state.update(queued_uploads=self.outbox.pending_media_count())
            return False
        uploaded_any = False
        seen: set[str] = set()
        # Items queued while this flush runs (the last chunk and the end of a
        # match) are sent in the same pass instead of waiting for the next one.
        while batch := [item for item in self.outbox.pending_media() if str(item["upload_id"]) not in seen]:
            seen.update(str(item["upload_id"]) for item in batch)
            if not self._flush_media_batch(batch):
                return uploaded_any
            uploaded_any = True
        return uploaded_any

    def _flush_media_batch(self, batch: list[dict]) -> bool:
        """Send ``batch`` in order; False at the first failure (retried later)."""
        for item in batch:
            upload_id = str(item["upload_id"])
            source_path = Path(str(item["local_source_path"]))
            media_type = str(item["media_type"])
            try:
                if media_type == "recording_finalize":
                    self._finalize_progressive(item)
                    self.prune_replays()
                    self.state.update(queued_uploads=self.outbox.pending_media_count(), last_error=None)
                    continue
                if not source_path.is_file():
                    raise ValueError("El archivo local pendiente ya no existe")
                part_index = int(upload_id.rsplit(":", 1)[1]) if media_type == "recording_chunk" else None
                upload = self.api.upload_resumable(
                    UUID(str(item["session_id"])), media_type, str(item["content_type"]), source_path,
                    **({"part_index": part_index} if part_index is not None else {}),
                )
                storage_key = str(upload["storage_key"])
                self.outbox.set_media_storage_key(upload_id, storage_key)
                self.outbox.mark_media_sent(upload_id)
                if str(item["media_type"]) == "recording":
                    # Kept for instant replay on the club TV; pruned by age and size.
                    self.prune_replays()
                else:
                    source_path.unlink(missing_ok=True)
                self.state.update(
                    last_uploaded_recording=storage_key,
                    queued_uploads=self.outbox.pending_media_count(),
                    last_error=None,
                )
            except (AgentApiError, OSError, ValueError) as error:
                self.outbox.mark_media_attempt(upload_id, str(error))
                self.state.update(
                    queued_uploads=self.outbox.pending_media_count(),
                    last_error=f"Subida pendiente: {error}",
                )
                return False
        return True

    def _queue_event_with_media(
        self, event: NormalizedCaptureEvent, seconds: int = 30, end_at: float | None = None,
    ) -> None:
        with self._recording_lock:
            if not self.state.snapshot().get("active_session_id"):
                raise ValueError("No hay un partido activo")
            self.sync_recording()
            if not self.recorder.running:
                raise ValueError("La cámara todavía no está grabando")
            source_path = self.config.resolved_storage_dir / "highlight-sources" / f"{event.source_id}.mp4"
            if end_at is None:
                self.recorder.export_recent_clip(source_path, seconds=seconds)
            else:
                self.recorder.export_recent_clip(source_path, seconds=seconds, end_at=end_at)
            session_id = str(self.state.snapshot()["active_session_id"])
            self.outbox.enqueue(event, session_id=session_id, local_source_path=source_path)
            self.state.update(queued_events=self.outbox.pending_count())

    def trigger(self) -> dict[str, object]:
        occurred_at = datetime.now(timezone.utc)
        event = manual_event(occurred_at)
        event = NormalizedCaptureEvent(
            source_id=event.source_id,
            event_type=event.event_type,
            occurred_at=event.occurred_at,
            buffer_start_at=occurred_at - timedelta(seconds=30),
            buffer_end_at=occurred_at,
        )
        self._queue_event_with_media(event)
        result = self.flush_outbox()
        if result:
            return result
        self.state.update(queued_events=self.outbox.pending_count())
        return {"accepted": False, "queued": True, "source_id": event.source_id}

    def _gesture_status(self, status: str, detail: str) -> None:
        on_substream = self._detector_on_substream()
        if on_substream and status == "running":
            detail = f"{detail} · señal liviana"
        self.state.update(gesture_detector_status=status, gesture_detector_detail=detail)
        if not on_substream:
            return
        if status == "running":
            self._substream_failures = 0
        elif status in {"reconnecting", "unavailable"}:
            self._substream_failures += 1
            if self._substream_failures >= DETECTOR_SUBSTREAM_FAILURES:
                # The secondary stream does not answer: back to the main one for good.
                self._set_detector_choice("main-forced")

    # -- Detector stream -------------------------------------------------
    # The recording always uses the camera's main stream (4K stays 4K). The
    # detector only needs to *see* the gesture: on computers too slow to decode
    # 4K H.265 several times per second it moves to the camera's light
    # secondary stream, keeps that choice, and returns to the main stream if
    # the secondary one never answers.

    def _detector_key(self) -> str:
        camera = self.config.camera
        return f"{camera.host}|{camera.rtsp_port}|{camera.stream_path}"

    def _load_detector_choices(self) -> dict[str, str]:
        try:
            value = json.loads(self._detector_choice_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(key): str(item) for key, item in value.items()} if isinstance(value, dict) else {}

    def _set_detector_choice(self, choice: str) -> None:
        if self._detector_choices.get(self._detector_key()) == choice:
            return
        self._detector_choices[self._detector_key()] = choice
        self._detector_slow_since = None
        self._substream_failures = 0
        try:
            self._detector_choice_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._detector_choice_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self._detector_choices), encoding="utf-8")
            temporary.replace(self._detector_choice_path)
        except OSError:
            pass
        self.state.update(gesture_detector_stream="sub" if choice == "sub" else "main")

    def _detector_on_substream(self) -> bool:
        substream = self.config.detector_substream_url
        return bool(substream) and self.gesture_monitor.source == substream

    def _detector_source(self) -> str:
        substream = self.config.detector_substream_url
        choice = self._detector_choices.get(self._detector_key())
        preference = int(getattr(self.config, "pose_stream", 1) or 0)
        if not substream or choice == "main-forced" or preference == 2:
            return self.config.media_rtsp_url
        # The light stream is the detector's best input, not a fallback for slow
        # computers: it is analysed at 15 FPS, the 4K one at 5. A fast computer
        # that never "fell behind" used to stay on the main stream at 5 FPS,
        # where a short gesture fits between two analysed frames.
        if preference == 1 or choice == "sub":
            return substream
        return self.config.media_rtsp_url

    def preview_source(self) -> tuple[str, bool]:
        """Live-view source when it is not fed by the detector's frames.

        Full quality when idle; during a match, the light stream through the
        relay (no extra camera connection) or a cheap rendering of the main one.
        """
        if not self.state.snapshot().get("recording"):
            return self.config.media_rtsp_url, False
        substream = self.config.detector_substream_url
        if substream and self._detector_choices.get(self._detector_key()) != "main-forced":
            return substream, True
        return self.config.media_rtsp_url, True

    def shares_detector_frames(self) -> bool:
        """During a match the live view reuses the detector's decoded frames."""
        return bool(self.state.snapshot().get("recording")) and self.gesture_monitor.running and self.live_frames.active

    def _watch_detector_speed(self, fps: float, now: float | None = None) -> None:
        if self._detector_on_substream() or not self.config.detector_substream_url:
            self._detector_slow_since = None
            return
        if self._detector_choices.get(self._detector_key()) == "main-forced":
            return
        now = time.monotonic() if now is None else now
        if fps <= 0 or fps >= DETECTOR_MIN_FPS:
            self._detector_slow_since = None
            return
        if self._detector_slow_since is None:
            self._detector_slow_since = now
        elif now - self._detector_slow_since >= DETECTOR_SLOW_SECONDS:
            # Applied by the background loop: the monitor cannot restart itself
            # from inside its own callback.
            self._set_detector_choice("sub")

    def _gesture_observation(
        self,
        raised: bool,
        confidence: float,
        people: int,
        tracked_people: int,
        fps: float,
        inference_ms: float,
        observed_at: datetime,
    ) -> None:
        self.state.update(
            gesture_last_frame_at=observed_at.isoformat(),
            gesture_people_count=people,
            gesture_tracked_people=tracked_people,
            gesture_arms_raised=raised,
            gesture_pose_confidence=confidence,
            gesture_inference_fps=round(fps, 2),
            gesture_inference_ms=round(inference_ms, 1),
        )
        self._watch_detector_speed(fps)

    def _handle_gesture(self, confidence: float, occurred_at: datetime) -> None:
        if self.config.camera.detection_mode != "arms_up":
            return
        active_session_id = self.state.snapshot().get("active_session_id")
        previous = self._previous_match
        # A gesture from before the last match ended is that match's (a second
        # look can confirm it after the next match has started).
        late = previous is not None and occurred_at <= previous["ended_at"]  # type: ignore[operator]
        if not late and not active_session_id:
            return
        session_id = str(previous["session_id"]) if late else str(active_session_id)  # type: ignore[index]
        event = gesture_event(
            occurred_at,
            confidence,
            threshold=self.config.pose_keypoint_confidence,
        )
        if event is None:
            return
        event = NormalizedCaptureEvent(
            source_id=event.source_id,
            event_type=event.event_type,
            occurred_at=event.occurred_at,
            confidence=event.confidence,
            buffer_start_at=occurred_at - timedelta(seconds=self._seconds_before(session_id, occurred_at)),
            buffer_end_at=occurred_at + timedelta(seconds=self.highlight_after_seconds),
        )
        self.state.update(
            last_gesture_at=occurred_at.isoformat(),
            last_gesture_confidence=confidence,
        )
        clip = threading.Thread(
            target=self._process_late_gesture if late else self._process_gesture_event,
            args=(event, previous) if late else (event,),
            name=f"highlight-{event.source_id[:8]}",
            daemon=True,
        )
        if late and session_id in self._looking:
            self._late_clips.setdefault(session_id, []).append(clip)
        clip.start()

    def _seconds_before(self, session_id: str, occurred_at: datetime) -> int:
        """How much before the gesture its video starts: 30 s, or where the previous video ended.

        Two points played close together used to give two videos sharing most
        of their footage. The second one now starts where the first ended.
        """
        after = timedelta(seconds=self.highlight_after_seconds)
        before = HIGHLIGHT_BEFORE_SECONDS
        with self._highlight_lock:
            last_end = self._highlight_end.get(session_id)
            # Only a later gesture is shortened: one confirmed out of order keeps its 30 s.
            if last_end is not None and occurred_at + after > last_end:
                before = min(before, max(MIN_HIGHLIGHT_BEFORE_SECONDS, int((occurred_at - last_end).total_seconds())))
            if last_end is None or occurred_at + after > last_end:
                self._highlight_end.pop(session_id, None)
                self._highlight_end[session_id] = occurred_at + after
            while len(self._highlight_end) > 6:      # a few matches back is plenty
                self._highlight_end.pop(next(iter(self._highlight_end)))
        return before

    @staticmethod
    def _clip_seconds(event: NormalizedCaptureEvent, default: int) -> int:
        if event.buffer_start_at and event.buffer_end_at and event.buffer_end_at > event.buffer_start_at:
            seconds = round((event.buffer_end_at - event.buffer_start_at).total_seconds(), 3)
            return int(seconds) if seconds.is_integer() else seconds  # type: ignore[return-value]
        return default

    def _process_late_gesture(self, event: NormalizedCaptureEvent, match: dict[str, object]) -> None:
        """A highlight of the match that already ended, cut from its recording."""
        session_id = str(match["session_id"])
        with self._event_lock:
            try:
                cutter = LocalRecorder(
                    self.config.resolved_storage_dir, runner=getattr(self.recorder, "runner", subprocess.run),
                )
                cutter.session_dir = self._match_dir(session_id) / "segments"
                cutter.rotation_degrees = int(match.get("rotation") or 0)  # type: ignore[arg-type]
                source_path = self.config.resolved_storage_dir / "highlight-sources" / f"{event.source_id}.mp4"
                cutter.export_recent_clip(
                    source_path, seconds=self._clip_seconds(event, HIGHLIGHT_BEFORE_SECONDS + self.highlight_after_seconds),
                    end_at=event.buffer_end_at.timestamp() if event.buffer_end_at else None,
                )
                self.outbox.enqueue(event, session_id=session_id, local_source_path=source_path)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.state.update(last_error=f"No se pudo guardar el gesto del partido anterior: {error}")
                return
        self.state.update(queued_events=self.outbox.pending_count())
        self.flush_outbox()

    def _process_gesture_event(
        self,
        event: NormalizedCaptureEvent,
    ) -> None:
        # Keep recording past the gesture before cutting, outside the locks so
        # the recorder and later gestures are never held up meanwhile.
        # A gesture the second look confirmed happened a while ago: its seconds
        # are already recorded, so there is less (or nothing) to wait for.
        if event.buffer_end_at and event.buffer_end_at > event.occurred_at:
            remaining = (event.buffer_end_at - datetime.now(timezone.utc)).total_seconds()
            if remaining > 0:
                self._stop.wait(min(remaining, (event.buffer_end_at - event.occurred_at).total_seconds()))
        # Clip extraction is serialized because ffmpeg reads the same rolling
        # buffer, but valid gestures are queued as threads instead of being
        # silently discarded while the previous clip is still being assembled.
        with self._event_lock:
            try:
                self._queue_event_with_media(
                    event, seconds=self._clip_seconds(event, HIGHLIGHT_BEFORE_SECONDS + self.highlight_after_seconds),
                    end_at=event.buffer_end_at.timestamp() if event.buffer_end_at else None,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.state.update(last_error=f"No se pudo guardar el gesto: {error}")
                return
        self.state.update(queued_events=self.outbox.pending_count())
        self.flush_outbox()

    def _sync_gesture_monitor(self) -> None:
        snapshot = self.state.snapshot()
        session_active = bool(snapshot.get("active_session_id"))
        should_run = (
            session_active
            and self.config.camera.detection_mode == "arms_up"
            and bool(self.config.camera.host)
        )
        if should_run:
            source = self._detector_source()
            detector = self.gesture_monitor.detector
            if source == self.config.detector_substream_url:
                # Light stream: analysed at its own size, decoded at 15 FPS so
                # the live view stays smooth (the detector takes the newest).
                detector.frame_size = (1280, 720)
                detector.decode_fps = max(5, min(25, int(self.config.pose_detector_fps or 15)))
            else:
                detector.frame_size = None
                detector.decode_fps = 5
            # start() is a no-op when the source is unchanged and restarts the
            # detector when it moves between the main and the light stream.
            self.gesture_monitor.start(source)
            return
        if self.gesture_monitor.running:
            self.gesture_monitor.stop()
        if self.config.camera.detection_mode != "arms_up":
            self._gesture_status("disabled", "Detección configurada como manual")
        elif not session_active:
            self._gesture_status("idle", "Iniciá la grabación para detectar gestos")
        elif not self.config.camera.host:
            self._gesture_status("offline", "Esperando señal de la cámara")

    def flush_outbox(self) -> dict[str, object] | None:
        if not self._outbox_flush_lock.acquire(blocking=False):
            return None
        try:
            return self._flush_outbox()
        finally:
            self._outbox_flush_lock.release()

    def _flush_outbox(self) -> dict[str, object] | None:
        if not self.api:
            return None
        for item in self.outbox.pending():
            try:
                event_payload = item["payload"]
                session_id = event_payload.get("session_id") or self.state.snapshot().get("active_session_id")
                if not session_id:
                    raise ValueError("El evento pendiente no tiene una sesión asociada")
                local_source_path = Path(str(event_payload["local_source_path"])) if event_payload.get("local_source_path") else None
                source_storage_key = str(event_payload["source_storage_key"]) if event_payload.get("source_storage_key") else None
                if not source_storage_key:
                    if local_source_path is None or not local_source_path.is_file():
                        raise ValueError("Falta el clip local del momento")
                    upload = self.api.upload_resumable(UUID(str(session_id)), "highlight_source", "video/mp4", local_source_path)
                    source_storage_key = str(upload["storage_key"])
                    self.outbox.set_source_storage_key(str(item["source_id"]), source_storage_key)
                event = NormalizedCaptureEvent(
                    source_id=str(event_payload["source_id"]),
                    event_type=str(event_payload["event_type"]),
                    occurred_at=datetime.fromisoformat(str(event_payload["occurred_at"])),
                    confidence=float(event_payload["confidence"]) if event_payload.get("confidence") is not None else None,
                    buffer_start_at=datetime.fromisoformat(str(event_payload["buffer_start_at"])) if event_payload.get("buffer_start_at") else None,
                    buffer_end_at=datetime.fromisoformat(str(event_payload["buffer_end_at"])) if event_payload.get("buffer_end_at") else None,
                    source_storage_key=source_storage_key,
                )
                response = self.api.submit_event(UUID(str(session_id)), event)
                self.outbox.mark_sent(str(item["source_id"]))
                if local_source_path:
                    local_source_path.unlink(missing_ok=True)
                self.state.update(queued_events=self.outbox.pending_count(), last_error=None)
                return {"accepted": True, "event": response}
            except (AgentApiError, ValueError) as error:
                self.state.update(queued_events=self.outbox.pending_count(), last_error=str(error))
                return None
        return None

    def update_config(self, changes: dict[str, object]) -> dict[str, object]:
        connection_changed = bool({"cloud_api_url", "agent_token"}.intersection(changes))
        camera_changes = changes.pop("camera", None)
        connection_changed = connection_changed or bool(
            isinstance(camera_changes, dict) and "camera_id" in camera_changes
        )
        detector_keys = {
            "pose_model", "pose_device", "pose_rotation_degrees", "pose_roi", "pose_far_zone",
            "gesture_cooldown_seconds", *DETECTOR_SETTINGS,
        }
        detector_changed = bool(detector_keys.intersection(changes))
        if "pose_roi" in changes:
            changes["pose_roi"] = normalize_roi(changes["pose_roi"])
        for key, value in changes.items():
            if hasattr(self.config, key) and value is not None:
                setattr(self.config, key, value)
        if isinstance(camera_changes, dict):
            for key, value in camera_changes.items():
                if hasattr(self.config.camera, key) and value is not None:
                    setattr(self.config.camera, key, value)
        save_config(self.config_path, self.config)
        self.api = AgentApiClient(self.config.cloud_api_url, self.config.agent_token) if self.config.agent_token else None
        if connection_changed and self.api and self.config.camera.camera_id:
            self.sync_cloud_config()
            self.check_camera()
        if detector_changed:
            self._restart_gesture_monitor()
        return self.safe_status()

    def _restart_gesture_monitor(self) -> None:
        self.gesture_monitor.stop()
        self.gesture_monitor = self._build_gesture_monitor()
        self._sync_gesture_monitor()

    def run_background(self) -> None:
        self.health.start()
        threading.Thread(target=self.watch_recording, name="recording-watchdog", daemon=True).start()
        threading.Thread(target=self.watch_progressive_upload, name="progressive-upload", daemon=True).start()
        threading.Thread(target=self.watch_heartbeat, name="heartbeat-keeper", daemon=True).start()
        try:
            self.recover_orphaned_recordings()
        except Exception as error:
            self.state.update(last_error=f"Recuperando partidos: {error}")
        self.prune_replays()
        self.sync_cloud_config()
        self.check_camera()
        self.sync_recording()
        self._sync_gesture_monitor()
        while not self._stop.wait(max(10, self.config.heartbeat_seconds)):
            self.sync_cloud_config()
            self.check_camera()
            self.sync_recording()
            self._sync_gesture_monitor()
            self.flush_outbox()
            self.flush_media_outbox()
            self.flush_gesture_samples()
            try:
                # Cheap when there is nothing to do; catches any match left on
                # disk without waiting for the next restart.
                self.recover_orphaned_recordings()
            except Exception as error:
                self.state.update(last_error=f"Recuperando partidos: {error}")

    def stop(self) -> None:
        self._stop.set()
        self.health.stop()
        self.gesture_monitor.stop()
        self.stop_recording()
