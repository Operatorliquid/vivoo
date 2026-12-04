from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
import shutil
import subprocess
import sys
import threading
import time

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


def decode_stride(fps: int) -> int:
    """How many decoded frames FFmpeg skips for a live source analysed at ``fps``.

    Cameras deliver 15 to 30 pictures per second. Keeping one of every two or
    three still leaves more than the detector asks for, and saves resizing 4K
    pictures nobody will look at.
    """
    return 1 if fps >= 10 else 2 if fps >= 6 else 3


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
    """Decode RTSP with FFmpeg TCP transport and yield BGR NumPy frames."""
    for frame, _ in stream_timed_frames(
        rtsp_url, stop_event, width, height, fps, rotation_degrees, drop_stale, on_frame,
    ):
        yield frame


def stream_timed_frames(
    rtsp_url: str,
    stop_event: threading.Event,
    width: int = 640,
    height: int = 360,
    fps: int = 5,
    rotation_degrees: int = 0,
    drop_stale: bool | None = None,
    on_frame: Callable[[object], None] | None = None,
    realtime: bool = False,
    pacer: "FramePacer | None" = None,
) -> Iterator[tuple[object, float | None]]:
    """Yield ``(frame, filmed_at)`` pairs; ``filmed_at`` is ``None`` for files.

    Live sources never build a backlog: when inference is slower than the
    camera the oldest waiting pictures are discarded (a backlog made gestures
    arrive seconds late on slower computers). They are also immune to network
    hiccups: frames that reach the computer in a burst are spread back over the
    time they were filmed in (``filmed_at``, seconds on a steady clock) and
    analysed one by one, instead of being thrown away as "stale".
    Files are decoded frame by frame so evaluations stay deterministic.
    ``realtime`` plays a file as if it were a camera (tests and simulations).
    ``pacer`` lets the caller read how steady the feed is (health report).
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
    camera = rtsp_url.lower().startswith(("rtsp://", "rtsps://"))
    live = camera or realtime
    use_hardware = camera and _HARDWARE_DECODING["enabled"]
    input_options = ["-rtsp_transport", "tcp", "-timeout", "8000000"] if camera else []
    if realtime and not camera:
        input_options = ["-re"]
    if use_hardware:
        input_options = ["-hwaccel", "auto", *input_options]
    if live:
        # Frames are picked by count, never by their timestamps: on a hiccuping
        # network a whole burst carries the same timestamp, and a rate filter
        # would keep one frame of the burst and repeat old ones to fill the gap.
        stride = decode_stride(fps)
        select = f"select='not(mod(n\\,{stride}))'," if stride > 1 else ""
        video_filter = f"{select}{rotations[rotation_degrees]}scale={width}:{height}"
        rate_options = ["-fps_mode", "passthrough"]
    else:
        video_filter = f"fps={fps},{rotations[rotation_degrees]}scale={width}:{height}"
        rate_options = []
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
        video_filter,
        *rate_options,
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
                yield frame, None
        else:
            waiting = FrameQueue(max(2, round(fps * QUEUE_SECONDS)))
            reader = threading.Thread(
                target=_drain_frames,
                args=(read_frame, waiting, stop_event, on_frame, pacer or FramePacer(fps)),
                name="courtvision-frames",
                daemon=True,
            )
            reader.start()
            while not stop_event.is_set():
                item = waiting.take(timeout=1.0)
                if item is None:
                    if waiting.finished:
                        break
                    continue
                delivered += 1
                yield item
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


# How much video may wait for the detector: enough to hold a whole burst.
QUEUE_SECONDS = 0.6


class FramePacer:
    """Tells when each frame was filmed, and which ones the detector needs.

    A camera films at a steady pace, but its frames can reach the computer in
    bursts (ten at once, then half a second of nothing). The pacer follows the
    arrivals with a steady clock: every frame is placed one interval after the
    previous one, a little faster or slower (at most 15%) to stay with the
    arrivals. Only a silence longer than a second is taken as real.
    """

    GAIN = 0.5
    MAX_CORRECTION = 0.15
    JUMP_SECONDS = 1.0
    WARM_UP_FRAMES = 25

    def __init__(self, fps: float) -> None:
        self.step = 1.0 / max(1.0, float(fps))
        self.interval = 0.04
        self._arrivals: deque[float] = deque(maxlen=400)
        self._filmed_at: float | None = None
        self._next = 0.0
        self.bursts = 0          # frames that arrived together with the previous one
        self.longest_gap = 0.0   # longest silence between two frames, in seconds
        self.frames = 0

    def filmed_at(self, arrival: float) -> float:
        """Steady time of the frame that arrived at ``arrival`` (same clock)."""
        arrivals = self._arrivals
        if arrivals:
            gap = arrival - arrivals[-1]
            if gap > self.JUMP_SECONDS:
                arrivals.clear()   # the feed stopped: measure the pace again
            else:
                self.longest_gap = max(self.longest_gap, gap)
                if gap < self.interval * 0.25:
                    self.bursts += 1
        arrivals.append(arrival)
        self.frames += 1
        if len(arrivals) < self.WARM_UP_FRAMES:
            # The camera's pace is not known yet: go by the arrivals meanwhile.
            previous = self._filmed_at
            self._filmed_at = arrival if previous is None else max(arrival, previous + 0.001)
            return self._filmed_at
        measured = (arrivals[-1] - arrivals[0]) / (len(arrivals) - 1)
        if 1 / 120 <= measured <= 0.5:
            self.interval = measured
        if self._filmed_at is None:
            self._filmed_at = arrival
            return arrival
        lag = arrival - self._filmed_at - self.interval
        if lag > self.JUMP_SECONDS:
            self._filmed_at = arrival
        else:
            correction = max(-self.MAX_CORRECTION, min(self.MAX_CORRECTION, self.GAIN * lag))
            self._filmed_at += self.interval * (1 + correction)
        return self._filmed_at

    def wanted(self, filmed_at: float) -> bool:
        """Thin the frames down to the detector's rate, by the time they were filmed."""
        if filmed_at + 1e-6 < self._next:
            return False
        self._next = max(self._next, filmed_at - self.step) + self.step
        return True

    def take_stats(self) -> dict[str, float]:
        """Feed quality since the last call (for the health report)."""
        stats = {
            "frames": float(self.frames),
            "burst_share": round(self.bursts / self.frames, 3) if self.frames else 0.0,
            "longest_gap_ms": round(self.longest_gap * 1000.0),
            "camera_fps": round(1.0 / self.interval, 1) if self.interval > 0 else 0.0,
        }
        self.frames = self.bursts = 0
        self.longest_gap = 0.0
        return stats


class FrameQueue:
    """Short waiting line: when it is full the oldest frame gives way."""

    def __init__(self, capacity: int = 2) -> None:
        self._condition = threading.Condition()
        self._frames: deque[tuple[object, float | None]] = deque()
        self.capacity = max(1, capacity)
        self.finished = False
        self.dropped = 0

    def put(self, frame: object, filmed_at: float | None = None) -> None:
        with self._condition:
            if len(self._frames) >= self.capacity:
                self._frames.popleft()
                self.dropped += 1
            self._frames.append((frame, filmed_at))
            self._condition.notify()

    def finish(self) -> None:
        with self._condition:
            self.finished = True
            self._condition.notify()

    def take(self, timeout: float) -> tuple[object, float | None] | None:
        with self._condition:
            if not self._frames and not self.finished:
                self._condition.wait(timeout)
            return self._frames.popleft() if self._frames else None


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
    latest,
    stop_event: threading.Event,
    on_frame: Callable[[object], None] | None = None,
    pacer: FramePacer | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    try:
        while not stop_event.is_set():
            frame = read_frame()
            if frame is None:
                break
            if pacer is None:
                # Every decoded frame feeds the live view; the detector only
                # takes the newest one when it is ready.
                _tap(on_frame, frame)
                latest.put(frame)
                continue
            filmed_at = pacer.filmed_at(clock())
            if pacer.wanted(filmed_at):
                _tap(on_frame, frame)
                latest.put(frame, filmed_at)
    except (OSError, ValueError):
        pass
    finally:
        latest.finish()
