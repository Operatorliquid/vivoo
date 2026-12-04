"""Training examples for the gesture judge: one player's skeleton around a moment.

The rules decide with a stopwatch (arms up for so many tenths of a second), so
a smash and a short celebration look alike to them. What tells them apart is
the whole movement: how the arms went up, whether one came down fast and alone.
Every time the detector has to judge (a highlight it makes, a doubt it sends to
the second look) the skeleton of that player for the seconds before and after
is kept here: 17 points per frame, no picture.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import threading

BEFORE_SECONDS = 2.5
AFTER_SECONDS = 1.5
KEEP_SECONDS = 6.0
MAX_PENDING = 8


def flat_keypoints(person: object) -> list[float] | None:
    """17 x (x, y, confidence), 0-1 across the picture, as one flat list."""
    keypoints = getattr(person, "keypoints", None)
    if not keypoints:
        return None
    return [round(float(value), 4) for point in keypoints for value in point[:3]]


class SampleRecorder:
    def __init__(self, on_sample: Callable[[dict[str, object]], None]) -> None:
        self.on_sample = on_sample
        self._frames: deque[tuple[float, tuple]] = deque()
        self._pending: list[dict[str, object]] = []
        self._lock = threading.Lock()

    def frame(self, persons, at: float) -> None:
        """One analysed frame (steady clock). Finishes the samples whose 'after' has passed."""
        ready: list[dict[str, object]] = []
        with self._lock:
            self._frames.append((at, tuple(persons)))
            while self._frames and at - self._frames[0][0] > KEEP_SECONDS:
                self._frames.popleft()
            waiting = []
            for pending in self._pending:
                (ready if at - float(pending["_at"]) >= AFTER_SECONDS else waiting).append(pending)  # type: ignore[arg-type]
            self._pending = waiting
            built = [self._build(pending) for pending in ready]
        for sample in built:
            try:
                self.on_sample(sample)
            except Exception:   # collecting examples must never disturb the detector
                pass

    def mark(self, kind: str, moment: float, place: tuple[tuple[float, float], float] | None, **info: object) -> None:
        """A moment worth an example: ``moment`` on the steady clock, ``place`` = (centre, body height)."""
        if place is None:
            return
        with self._lock:
            if len(self._pending) < MAX_PENDING:
                self._pending.append({"_at": moment, "_place": place, "kind": kind, **info})

    def _build(self, pending: dict[str, object]) -> dict[str, object]:
        at = float(pending["_at"])  # type: ignore[arg-type]
        (cx, cy), body = pending["_place"]  # type: ignore[misc]
        reach = max(0.12, float(body) * 0.9)
        frames: list[dict[str, object]] = []
        for moment, persons in self._frames:
            if moment < at - BEFORE_SECONDS or moment > at + AFTER_SECONDS:
                continue
            best = None
            for person in persons:
                center = getattr(person, "center", None)
                if center is None:
                    continue
                distance = max(abs(center[0] - cx), abs(center[1] - cy))
                if distance <= reach and (best is None or distance < best[0]):
                    best = (distance, person)
            if best is not None:
                # follow the player: the next frame is looked for around where this one was
                cx, cy = best[1].center
            frames.append({"t": round(moment - at, 3), "k": flat_keypoints(best[1]) if best is not None else None})
        sample = {key: value for key, value in pending.items() if not key.startswith("_")}
        sample.update(center=[round(float(pending["_place"][0][0]), 4), round(float(pending["_place"][0][1]), 4)],  # type: ignore[index]
                      body=round(float(body), 4), frames=frames)
        return sample
