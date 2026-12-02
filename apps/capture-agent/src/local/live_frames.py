"""Live view fed by the frames the detector already decodes.

During a match the club PC decodes the camera once: the detector analyses the
newest frame when it is ready and the live view shows every decoded frame. No
extra camera connection and no second decoder are needed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator


class LiveFrames:
    STALE_SECONDS = 3.0

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._frame: object | None = None
        self._sequence = 0
        self._published_at = 0.0

    def publish(self, frame: object) -> None:
        with self._condition:
            self._frame = frame
            self._sequence += 1
            self._published_at = time.monotonic()
            self._condition.notify_all()

    @property
    def active(self) -> bool:
        return self._frame is not None and time.monotonic() - self._published_at <= self.STALE_SECONDS

    def frames(self, fps: int, stop: threading.Event | None = None) -> Iterator[object]:
        """Yield new frames at most ``fps`` times per second until the feed stops."""
        interval = 1.0 / max(1, fps)
        seen = -1
        next_at = 0.0
        while stop is None or not stop.is_set():
            with self._condition:
                if self._sequence == seen or self._frame is None:
                    self._condition.wait(self.STALE_SECONDS)
                if self._sequence == seen or not self.active:
                    return
                frame, seen = self._frame, self._sequence
            now = time.monotonic()
            if now < next_at:
                time.sleep(next_at - now)
            next_at = max(now, next_at) + interval
            yield frame


def encode_jpeg(frame: object, quality: int = 80) -> bytes | None:
    try:
        import cv2
    except ImportError:
        return None
    ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    return buffer.tobytes() if ok else None
