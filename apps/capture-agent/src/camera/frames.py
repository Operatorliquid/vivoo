from __future__ import annotations

from collections.abc import Callable, Iterator
import shutil
import subprocess
import sys
import threading

# Hardware decoding keeps a 4K/8 MP camera from saturating the club computer.
# FFmpeg falls back to software when no decoder is available; if a GPU driver
# still fails to deliver frames, it is disabled for the rest of the process.
_HARDWARE_DECODING = {"enabled": True}

# On Windows the decoders feeding the detector and the recorder run above
# normal priority so updates, antivirus scans or a browser never starve them.
ABOVE_NORMAL_PRIORITY = 0x00008000 if sys.platform == "win32" else 0


def priority_flags() -> int:
    return ABOVE_NORMAL_PRIORITY


def hardware_decoding_enabled() -> bool:
    return _HARDWARE_DECODING["enabled"]


def stream_bgr_frames(
    rtsp_url: str,
    stop_event: threading.Event,
    width: int = 640,
    height: int = 360,
    fps: int = 5,
    rotation_degrees: int = 0,
    drop_stale: bool | None = None,
    on_frame: Callable[[object], None] | None = None,
) -> Iterator[object]:
    """Decode RTSP with FFmpeg TCP transport and yield BGR NumPy frames.

    Live sources drop stale frames: when inference is slower than the camera,
    the consumer always receives the newest picture instead of an ever-growing
    backlog (which made gestures arrive seconds late on slower computers).
    Files are decoded frame by frame so evaluations stay deterministic.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise OSError("FFmpeg no está instalado en el equipo local")
    try:
        import numpy as np
    except ImportError as error:
        raise OSError("NumPy no está instalado para el detector de pose") from error

    rotations = {
        0: "",
        90: "transpose=1,",
        180: "hflip,vflip,",
        270: "transpose=2,",
    }
    if rotation_degrees not in rotations:
        raise ValueError("La rotación debe ser 0, 90, 180 o 270 grados")
    live = rtsp_url.lower().startswith(("rtsp://", "rtsps://"))
    use_hardware = live and _HARDWARE_DECODING["enabled"]
    input_options = ["-rtsp_transport", "tcp", "-timeout", "8000000"] if live else []
    if use_hardware:
        input_options = ["-hwaccel", "auto", *input_options]
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        *input_options,
        "-i",
        rtsp_url,
        "-an",
        "-vf",
        f"fps={fps},{rotations[rotation_degrees]}scale={width}:{height}",
        "-pix_fmt",
        "bgr24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=priority_flags(),
    )
    frame_size = width * height * 3
    if drop_stale is None:
        drop_stale = live
    delivered = 0

    def read_frame() -> object | None:
        chunks = bytearray()
        while len(chunks) < frame_size and not stop_event.is_set():
            part = process.stdout.read(frame_size - len(chunks))
            if not part:
                break
            chunks.extend(part)
        if len(chunks) != frame_size:
            return None
        return np.frombuffer(chunks, dtype=np.uint8).reshape((height, width, 3))

    try:
        if process.stdout is None:
            raise OSError("FFmpeg no abrió la salida de video")
        if not drop_stale:
            while not stop_event.is_set():
                frame = read_frame()
                if frame is None:
                    break
                delivered += 1
                _tap(on_frame, frame)
                yield frame
        else:
            latest = _LatestFrame()
            reader = threading.Thread(
                target=_drain_frames,
                args=(read_frame, latest, stop_event, on_frame),
                name="courtvision-frames",
                daemon=True,
            )
            reader.start()
            while not stop_event.is_set():
                frame = latest.take(timeout=1.0)
                if frame is None:
                    if latest.finished:
                        break
                    continue
                delivered += 1
                yield frame
    finally:
        if use_hardware and delivered == 0 and not stop_event.is_set():
            _HARDWARE_DECODING["enabled"] = False
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        if process.stdout:
            process.stdout.close()


class _LatestFrame:
    """Single-slot mailbox: a newer frame replaces one that was never consumed."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._frame: object | None = None
        self.finished = False
        self.dropped = 0

    def put(self, frame: object) -> None:
        with self._condition:
            if self._frame is not None:
                self.dropped += 1
            self._frame = frame
            self._condition.notify()

    def finish(self) -> None:
        with self._condition:
            self.finished = True
            self._condition.notify()

    def take(self, timeout: float) -> object | None:
        with self._condition:
            if self._frame is None and not self.finished:
                self._condition.wait(timeout)
            frame, self._frame = self._frame, None
            return frame


def _tap(on_frame: Callable[[object], None] | None, frame: object) -> None:
    if on_frame is None:
        return
    try:
        on_frame(frame)
    except Exception:  # a viewer must never stop the detector
        pass


def _drain_frames(
    read_frame,
    latest: _LatestFrame,
    stop_event: threading.Event,
    on_frame: Callable[[object], None] | None = None,
) -> None:
    try:
        while not stop_event.is_set():
            frame = read_frame()
            if frame is None:
                break
            # Every decoded frame feeds the live view; the detector only takes
            # the newest one when it is ready.
            _tap(on_frame, frame)
            latest.put(frame)
    except (OSError, ValueError):
        pass
    finally:
        latest.finish()
