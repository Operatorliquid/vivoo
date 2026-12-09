"""A second, closer look at a doubtful gesture, in the full-quality recording.

The live detector watches the camera's light stream: fast, but a player at the
far side is a handful of blurry pixels there, and raised arms come and go from
one frame to the next. The match itself is being recorded in full quality a
few metres of cable away, on this computer's disk. So when the live detector
*doubts* (it saw arms up at one place, but not clearly or not for long enough),
the last seconds of the recording are opened, cut down to the square around
that player, and judged with the very same rules. Only then is it decided.

Nothing here runs in real time or touches the live detector, except for
sharing the pose model (one inference at a time).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from inference.samples import flat_keypoints

# Seconds of recording examined around the moment of doubt.
BEFORE_SECONDS = 2.2
AFTER_SECONDS = 2.4
# One of every two recorded frames is enough to judge a held gesture.
FRAME_STRIDE = 2
# The recording is cut into segments; the one holding the moment must be closed.
WAIT_SECONDS = 14.0
# Square examined around the player, in recorded pixels.
MIN_SIDE = 640
MAX_SIDE = 1280
# Doubts that may wait their turn. A look works on what is already recorded, so
# waiting costs nothing but time; with three, a burst of gestures dropped the
# fourth doubt for good (26 asked, 19 examined in one test at the club).
PENDING = 12
# How far from the doubted spot a player may be, as a share of the square
# (the square is three body heights wide, so about one body height).
NEARBY = 0.33
# After a confirmation the example keeps this much more of the movement.
SAMPLE_AFTER_SECONDS = 1.5


@dataclass(frozen=True)
class Doubt:
    center: tuple[float, float]      # where the player is, 0-1 across the picture
    body_height_ratio: float         # the player's height, as a share of the picture
    at: float                        # when, as time.time()


def crop_square(
    center: tuple[float, float], body_height_ratio: float, width: int, height: int,
) -> tuple[int, int, int]:
    """(side, left, top) of the square to examine, kept inside the picture."""
    side = int(max(MIN_SIDE, min(MAX_SIDE, body_height_ratio * height * 3.0)))
    side = min(side, width, height) // 2 * 2
    left = int(min(max(center[0] * width - side / 2, 0), width - side)) // 2 * 2
    top = int(min(max(center[1] * height - side / 2, 0), height - side)) // 2 * 2
    return side, left, top


def segments_for(
    closed: list[tuple[Path, float]], start: float, end: float, segment_seconds: float,
) -> tuple[list[Path], float] | None:
    """Closed segments covering ``start``-``end`` and how far into the first one ``start`` is.

    ``closed`` holds ``(path, time the segment was finished)`` in recording order.
    """
    chosen: list[Path] = []
    offset = 0.0
    previous_end: float | None = None
    for path, finished_at in closed:
        began_at = previous_end if previous_end is not None and finished_at - previous_end < segment_seconds * 2 else finished_at - segment_seconds
        previous_end = finished_at
        if finished_at <= start or began_at >= end:
            continue
        if not chosen:
            offset = max(0.0, start - began_at)
        chosen.append(path)
    if not chosen:
        return None
    return chosen, offset


def build_command(list_path: Path, offset: float, frames: int, side: int, left: int, top: int) -> list[str]:
    """FFmpeg command yielding the examined square, one of every two frames, raw."""
    return [
        shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-ss", f"{offset:.2f}", "-i", str(list_path),
        "-an",
        # By count, never by timestamp: frames recorded in a burst share one.
        "-vf", f"select='not(mod(n\\,{FRAME_STRIDE}))',crop={side}:{side}:{left}:{top}",
        "-fps_mode", "passthrough", "-frames:v", str(frames),
        "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1",
    ]


class SecondLook:
    """Queue of doubts, examined one at a time on a background thread."""

    def __init__(
        self,
        detector: object,
        segments: Callable[[], list[Path]],
        new_rules: Callable[[], object],
        on_confirmed: Callable[[float, float], None],
        segment_seconds: float = 5.0,
        camera_fps: Callable[[], float] = lambda: 25.0,
        wall_clock: Callable[[], float] = time.time,
        popen: Callable = subprocess.Popen,
        runner: Callable = subprocess.run,
        finished: bool = False,
    ) -> None:
        self.detector = detector
        # A match that is over: every segment is closed and there is nothing to wait for.
        self.finished = finished
        self._left_over: list[Doubt] = []     # doubts a stop found waiting; see take_pending()
        self.segments = segments
        self.new_rules = new_rules
        self.on_confirmed = on_confirmed
        self.segment_seconds = segment_seconds
        self.camera_fps = camera_fps
        self.wall_clock = wall_clock
        self.popen = popen
        self.runner = runner
        self._pending: deque[Doubt] = deque()
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._size: tuple[str, tuple[int, int]] | None = None
        self._settled: deque[tuple[float, float]] = deque(maxlen=8)   # highlights already made
        self.requested = 0
        self.examined = 0
        self.confirmed = 0
        self.skipped = 0
        self.last_seconds = 0.0
        self.last_error = ""
        self.confirmed_at: deque[str] = deque(maxlen=6)   # gesture moments it turned into highlights
        # Training examples: what the second look saw of the doubted player, and its verdict.
        self.on_sample: Callable[[dict[str, object]], None] | None = None
        self._look_frames: list[dict[str, object]] = []

    # -- called by the live detector ------------------------------------------------

    def request(self, center: tuple[float, float], body_height_ratio: float, at: float) -> bool:
        with self._condition:
            self.requested += 1
            if len(self._pending) >= PENDING:
                self.skipped += 1
                return False
            self._pending.append(Doubt(center, body_height_ratio, at))
            self._condition.notify()
        return True

    def settle(self, at: float, window: float) -> None:
        """A highlight was made at ``at``: doubts around it need no second look."""
        with self._condition:
            self._settled.append((at, window))
            kept = [doubt for doubt in self._pending if abs(doubt.at - at) > window]
            self.skipped += len(self._pending) - len(kept)
            self._pending = deque(kept)

    def start(self) -> None:
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            return
        # A thread that was told to stop may still be finishing: it keeps its
        # own stop signal, and a new one starts with a new signal.
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), name="courtvision-second-look", daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            # Not thrown away: the match they belong to is on disk, and whoever
            # ends it asks for them with take_pending().
            self._left_over.extend(self._pending)
            self._pending.clear()
            self._condition.notify()

    def take_pending(self) -> list[Doubt]:
        """The doubts still waiting (also those a stop left behind), which stop being this look's."""
        with self._condition:
            taken = self._left_over + list(self._pending)
            self._left_over = []
            self._pending.clear()
        return sorted(taken, key=lambda doubt: doubt.at)

    def stats(self) -> dict[str, object]:
        return {
            "requested": self.requested, "examined": self.examined, "confirmed": self.confirmed,
            "skipped": self.skipped, "last_seconds": round(self.last_seconds, 1),
            "last_error": self.last_error or None, "confirmed_at": list(self.confirmed_at),
        }

    # -- background work -------------------------------------------------------------

    def _run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            with self._condition:
                if not self._pending:
                    self._condition.wait(1.0)
                    continue
                doubt = self._pending.popleft()
            try:
                started = time.monotonic()
                confidence = self.examine(doubt)
                self.last_seconds = time.monotonic() - started
                if confidence is not None:
                    self.confirmed += 1
                    self.confirmed_at.append(time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(doubt.at)))
                    self.on_confirmed(confidence, doubt.at)
            except Exception as error:  # a second look must never disturb the match
                self.last_error = str(error)[:160]

    def _closed_segments(self) -> list[tuple[Path, float]]:
        closed: list[tuple[Path, float]] = []
        segments = self.segments()
        for path in segments if self.finished else segments[:-1]:     # the last one is still being written
            try:
                closed.append((path, path.stat().st_mtime))
            except OSError:
                continue
        return closed

    def _video_size(self, segment: Path) -> tuple[int, int] | None:
        key = str(segment.parent)
        if self._size is not None and self._size[0] == key:
            return self._size[1]
        try:
            probe = self.runner(
                [
                    shutil.which("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(segment),
                ],
                capture_output=True, text=True, timeout=20, check=True,
            )
            width, height = (int(value) for value in probe.stdout.strip().splitlines()[0].split("x")[:2])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return None
        if width < MIN_SIDE or height < MIN_SIDE:
            return None
        self._size = (key, (width, height))
        return width, height

    def examine(self, doubt: Doubt) -> float | None:
        """Judge one doubt on the recording; the gesture confidence when it is real."""
        start, end = doubt.at - BEFORE_SECONDS, doubt.at + AFTER_SECONDS
        deadline = self.wall_clock() + WAIT_SECONDS
        closed = self._closed_segments()
        while not self.finished and (not closed or closed[-1][1] < end) and self.wall_clock() < deadline:
            if self._stop.wait(0.5):
                with self._condition:
                    self._left_over.append(doubt)      # stopped while waiting: it is still owed a look
                return None
            closed = self._closed_segments()
        if any(abs(doubt.at - at) <= window for at, window in tuple(self._settled)):
            self.skipped += 1
            return None
        found = segments_for(closed, start, end, self.segment_seconds)
        if found is None:
            self.skipped += 1
            return None
        paths, offset = found
        size = self._video_size(paths[0])
        if size is None:
            self.skipped += 1
            return None
        side, left, top = crop_square(doubt.center, doubt.body_height_ratio, *size)
        fps = max(10.0, min(60.0, float(self.camera_fps() or 25.0)))
        step = FRAME_STRIDE / fps
        frames = max(8, round((end - start) / step))
        list_path = paths[0].parent / "second-look.txt"
        list_path.write_text(
            "".join("file '" + str(path.resolve()).replace("'", "'\\''") + "'\n" for path in paths),
            encoding="utf-8",
        )
        self.examined += 1
        # Where the doubted player is inside the square (it is not centred at the edges).
        target = (
            (doubt.center[0] * size[0] - left) / side,
            (doubt.center[1] * size[1] - top) / side,
        )
        try:
            confidence = self._judge(build_command(list_path, offset, frames, side, left, top), side, step, target)
        finally:
            list_path.unlink(missing_ok=True)
        if self.on_sample is not None and self._look_frames:
            try:
                self.on_sample({
                    "kind": "look", "verdict": "confirmed" if confidence is not None else "rejected",
                    "confidence": round(confidence, 3) if confidence is not None else None,
                    "at": round(doubt.at, 2), "center": [round(doubt.center[0], 4), round(doubt.center[1], 4)],
                    "body": round(doubt.body_height_ratio, 4), "frames": self._look_frames,
                })
            except Exception:   # examples must never disturb the second look
                pass
        return confidence

    def _judge(
        self, command: list[str], side: int, step: float, target: tuple[float, float] = (0.5, 0.5),
    ) -> float | None:
        import numpy as np

        from inference.yolo_pose import reference_for, remember_frame

        detector = self.detector
        model = detector._load_model()  # type: ignore[attr-defined]
        builder = detector.new_builder()  # type: ignore[attr-defined]
        rules = self.new_rules()
        # Its clip is cut by the gesture's own time, so the second look is in no
        # hurry: decoding 4K runs below everything else on the computer.
        low_priority = {"creationflags": 0x08000000 | 0x00004000} if sys.platform == "win32" else {}
        process = self.popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **low_priority,
        )
        history: deque[tuple[float, object]] = deque()
        frame_bytes = side * side * 3
        best: float | None = None
        index = 0
        self._look_frames = []
        confirmed_at: float | None = None
        try:
            while not self._stop.is_set():
                chunk = bytearray()
                while len(chunk) < frame_bytes:
                    part = process.stdout.read(frame_bytes - len(chunk))
                    if not part:
                        break
                    chunk.extend(part)
                if len(chunk) != frame_bytes:
                    break
                frame = np.frombuffer(chunk, dtype=np.uint8).reshape((side, side, 3))
                at = index * step
                index += 1
                reference = reference_for(history, at)
                remember_frame(history, at, frame)
                size = min(detector.image_size, side)  # type: ignore[attr-defined]
                background = getattr(detector, "predict_background", None)
                # In no hurry: the live detector keeps the model between its predictions.
                people = background(model, frame, size) if background else detector._predict(model, frame, 0, 0, size)  # type: ignore[attr-defined]
                # Only the doubted player counts: a neighbour inside the square
                # (or somebody behind the glass) is not what was asked about.
                persons = [
                    person for person in builder.build(people, frame, reference).persons
                    if person.center is not None
                    and abs(person.center[0] - target[0]) <= NEARBY and abs(person.center[1] - target[1]) <= NEARBY
                ]
                nearest = min(
                    persons, default=None,
                    key=lambda person: max(abs(person.center[0] - target[0]), abs(person.center[1] - target[1])),
                )
                self._look_frames.append({
                    "t": round(at - BEFORE_SECONDS, 3),
                    "k": flat_keypoints(nearest) if nearest is not None else None,
                })
                if confirmed_at is not None:
                    # Already decided: only the example is being completed, with
                    # how the arms came down (a second and a half is enough).
                    if at - confirmed_at >= SAMPLE_AFTER_SECONDS:
                        break
                    continue
                confidence = rules.observe(persons, at)  # type: ignore[attr-defined]
                if confidence is not None:
                    best = confidence if best is None else max(best, confidence)
                    if self.on_sample is None:
                        break
                    confirmed_at = at
        finally:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            if process.stdout:
                process.stdout.close()
        return best
