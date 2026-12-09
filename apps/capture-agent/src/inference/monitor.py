from __future__ import annotations

from collections.abc import Callable
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
import threading
import time

from inference.engine import GestureEngine
from inference.yolo_pose import PoseDetectorUnavailable, YoloPoseDetector


# A doubt: arms that look raised at one place in half of the frames of a
# quarter of a second. Loose on purpose; the second look decides.
DOUBT_HOLD_SECONDS = 0.25
DOUBT_POSITIVE_RATIO = 0.5
# A highlight holds the 30 seconds before its gesture and the 8 after. A gesture
# the second look confirms inside that stretch is already in that clip (another
# player celebrating the same point): it does not make a second highlight.
COVERED_BEFORE_SECONDS = 15.0
COVERED_AFTER_SECONDS = 8.0


class GestureMonitor:
    def __init__(
        self,
        detector: YoloPoseDetector,
        on_gesture: Callable[[float, datetime], None],
        on_status: Callable[[str, str], None],
        on_observation: Callable[[bool, float, int, int, float, float, datetime], None] | None = None,
        hold_seconds: float = 1.0,
        cooldown_seconds: float = 0.0,
        release_seconds: float = 0.75,
        minimum_wrist_lift_ratio: float = 0.10,
        minimum_local_motion: float = 0.03,
        max_positive_gap_seconds: float = 0.9,
        merge_window_seconds: float = 5.0,
        minimum_positive_ratio: float = 0.0,
        open_hold_seconds: float = 0.0,
        second_look_hold_seconds: float = 0.0,
        repeat_seconds: float = 20.0,
        second_look_open_hold_seconds: float = 0.0,
    ) -> None:
        self.detector = detector
        self.on_gesture = on_gesture
        self.on_status = on_status
        self.on_observation = on_observation
        self.hold_seconds = hold_seconds
        self.cooldown_seconds = cooldown_seconds
        # A gesture this soon after a highlight is the same celebration (arms go
        # up more than once): no second, nearly identical video. Later than this
        # it is another point, and the agent starts its clip where the previous
        # one ended.
        self.repeat_seconds = max(0.0, float(repeat_seconds))
        self.release_seconds = release_seconds
        self.minimum_wrist_lift_ratio = minimum_wrist_lift_ratio
        self.minimum_local_motion = minimum_local_motion
        self.max_positive_gap_seconds = max_positive_gap_seconds
        self._engine = GestureEngine(
            hold_seconds,
            cooldown_seconds,
            release_seconds,
            minimum_wrist_lift_ratio,
            minimum_local_motion,
            max_positive_gap_seconds,
            merge_window_seconds,
            minimum_positive_ratio,
        )
        # Second rule: arms wide open in a V count after a shorter hold. It runs
        # as its own engine over the same frames, seeing only the open-arms
        # pose; whichever rule completes first makes the highlight.
        self.merge_window_seconds = max(0.0, cooldown_seconds, merge_window_seconds)
        self.open_hold_seconds = max(0.25, open_hold_seconds) if open_hold_seconds > 0 else 0.0
        self._open_engine = GestureEngine(
            self.open_hold_seconds,
            cooldown_seconds,
            release_seconds,
            minimum_wrist_lift_ratio,
            minimum_local_motion,
            max_positive_gap_seconds,
            merge_window_seconds,
            minimum_positive_ratio,
        ) if self.open_hold_seconds else None
        self._last_gesture_at: float | None = None
        self._gesture_lock = threading.Lock()
        self._rules = dict(
            hold_seconds=hold_seconds, cooldown_seconds=cooldown_seconds, release_seconds=release_seconds,
            minimum_wrist_lift_ratio=minimum_wrist_lift_ratio, minimum_local_motion=minimum_local_motion,
            max_positive_gap_seconds=max_positive_gap_seconds, merge_window_seconds=merge_window_seconds,
            minimum_positive_ratio=minimum_positive_ratio, open_hold_seconds=open_hold_seconds,
        )
        # What the second look asks for: never less than the live rules.
        self._second_look_rules = dict(
            self._rules,
            hold_seconds=max(hold_seconds, second_look_hold_seconds),
            open_hold_seconds=max(open_hold_seconds, second_look_open_hold_seconds) if open_hold_seconds > 0 else 0.0,
        )
        # Doubts (arms that look raised, unclear or brief) go to a second look
        # in the recording when one is attached (see ``inference.second_look``).
        self.second_look = None
        self._doubt_engine: GestureEngine | None = None
        # Training examples (skeletons around each judged moment), when attached.
        self.samples = None
        self._frame_times: deque[float] = deque(maxlen=60)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._source = ""
        self._last_status: tuple[str, str] | None = None
        self._last_observation_at = 0.0

    def _set_status(self, status: str, detail: str) -> None:
        value = (status, detail)
        if value == self._last_status:
            return
        self._last_status = value
        self.on_status(status, detail)

    def fresh_rules(self) -> "GestureMonitor":
        """The second look's rules with a clean slate: the live ones, with its own longer holds."""
        return GestureMonitor(None, lambda *_: None, lambda *_: None, **self._second_look_rules)  # type: ignore[arg-type]

    def attach_samples(self, recorder) -> None:
        """Keep the skeleton around every judged moment as a training example."""
        self.samples = recorder
        if self.second_look is not None:
            self.second_look.on_sample = recorder.on_sample

    def attach_second_look(self, second_look) -> None:
        self.second_look = second_look
        if self.samples is not None:
            second_look.on_sample = self.samples.on_sample
        self._doubt_engine = GestureEngine(
            DOUBT_HOLD_SECONDS, 0.0, self.release_seconds, 0.0, 0.0,
            self.max_positive_gap_seconds, self.merge_window_seconds, DOUBT_POSITIVE_RATIO,
        )

    @staticmethod
    def _time_of_day(at: float) -> float:
        """Steady-clock moment as ``time.time()``."""
        return time.time() - max(0.0, time.monotonic() - at)

    def observe(self, persons, at: float) -> float | None:
        """Feed one analysed frame to the rules; the gesture confidence when one completes."""
        if self.samples is not None:
            self.samples.frame(persons, at)
        confidences = [self._engine.update(persons, at)]
        if self._open_engine is not None:
            confidences.append(self._open_engine.update(
                [replace(person, raised=person.open_arms) for person in persons], at,
            ))
        doubt = self._doubt_engine is not None and self._doubt_engine.update(
            [replace(person, raised=person.maybe_raised) for person in persons], at,
        ) is not None
        fired = [value for value in confidences if value is not None]
        with self._gesture_lock:
            recent = self._last_gesture_at is not None and (
                abs(at - self._last_gesture_at) < self.merge_window_seconds
                or 0.0 <= at - self._last_gesture_at < self.repeat_seconds
            )
            if fired and not recent:
                self._last_gesture_at = at
        if fired:
            if recent:
                return None  # the same celebration (or both rules completing on it): one highlight
            if self.second_look is not None:
                self.second_look.settle(
                    self._time_of_day(at), max(self.merge_window_seconds, COVERED_AFTER_SECONDS, self.repeat_seconds),
                )
            if self.samples is not None:
                plain = confidences[0] is not None
                engine = self._engine if plain else self._open_engine
                self.samples.mark(
                    "live", at, engine.last_fired_place if engine is not None else None,
                    rule="plain" if plain and len(fired) == 1 else "open" if not plain else "plain+open",
                    confidence=round(max(fired), 3), at=round(self._time_of_day(at), 2),
                )
            return max(fired)
        if doubt and not recent and self.second_look is not None:
            place = self._doubt_engine.last_fired_place  # type: ignore[union-attr]
            if place is not None:
                asked = self.second_look.request(place[0], place[1], self._time_of_day(at))
                if self.samples is not None and asked is not False:
                    self.samples.mark("doubt", at, place, at=round(self._time_of_day(at), 2))
        return None

    def confirm(self, confidence: float, at: float) -> None:
        """The second look found a real gesture at ``at`` (``time.time()``)."""
        steady = time.monotonic() - max(0.0, time.time() - at)
        with self._gesture_lock:
            if self._last_gesture_at is not None:
                apart = steady - self._last_gesture_at
                if abs(apart) < self.merge_window_seconds or -COVERED_BEFORE_SECONDS <= apart <= max(
                    COVERED_AFTER_SECONDS, self.repeat_seconds,
                ):
                    return  # already inside the highlight made meanwhile, or the same celebration
            self._last_gesture_at = max(steady, self._last_gesture_at or steady)
        self.on_gesture(confidence, datetime.fromtimestamp(at, timezone.utc))

    def take_pending_looks(self) -> list[object]:
        """Doubts the second look had not reached: the match that ends gets them looked at on its own recording."""
        take = getattr(self.second_look, "take_pending", None)
        return list(take()) if take is not None else []

    def take_near_misses(self) -> list[dict[str, object]]:
        """Raised arms that did not become a highlight since the last call."""
        taken: list[dict[str, object]] = []
        near_misses = self._engine.near_misses
        now, wall = time.monotonic(), time.time()
        while near_misses:
            try:
                item = dict(near_misses.popleft())
            except IndexError:
                break
            at = float(item.pop("at", now))  # type: ignore[arg-type]
            if self._last_gesture_at is not None and abs(at - self._last_gesture_at) < 3.0:
                continue  # the other rule did make a highlight of it
            # The engine clock is the steady one; the report wants the time of day.
            happened = wall - max(0.0, now - at)
            item["at"] = datetime.fromtimestamp(happened, timezone.utc).isoformat(timespec="seconds")
            taken.append(item)
        return taken

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def source(self) -> str:
        return self._source

    def start(self, source: str) -> None:
        if self.running and self._source == source:
            return
        self.stop()
        self._source = source
        self._last_status = None
        self._engine.reset()
        if self._open_engine is not None:
            self._open_engine.reset()
        self._last_gesture_at = None
        if self._doubt_engine is not None:
            self._doubt_engine.reset()
        if self.second_look is not None:
            self.second_look.start()
        self._frame_times.clear()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="courtvision-pose", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.second_look is not None:
            self.second_look.stop()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._thread = None

    def _run(self) -> None:
        self._set_status("loading", "Cargando detector de pose")
        while not self._stop.is_set():
            try:
                for frame in self.detector.stream(self._source, self._stop):
                    if self._stop.is_set():
                        return
                    now = time.monotonic()
                    self._frame_times.append(now)
                    fps = 0.0
                    if len(self._frame_times) > 1:
                        elapsed = self._frame_times[-1] - self._frame_times[0]
                        fps = (len(self._frame_times) - 1) / elapsed if elapsed > 0 else 0.0
                    # The engine works from 2 FPS; below that a one-second gesture
                    # can fall between frames, so the dashboard is told.
                    if len(self._frame_times) >= 10 and fps < 1.8:
                        self._set_status("degraded", f"Detector lento · {fps:.1f} FPS")
                    else:
                        self._set_status("running", "Analizando gesto de brazos")
                    if self.on_observation is not None and now - self._last_observation_at >= 1.0:
                        self._last_observation_at = now
                        self.on_observation(
                            frame.raised,
                            frame.confidence,
                            frame.people,
                            frame.tracked_people,
                            fps,
                            frame.inference_ms,
                            datetime.now(timezone.utc),
                        )

                    # Gestures are timed by when the frames were filmed, so a
                    # burst of delayed frames still counts as the half second
                    # it shows, not as the instant it arrived in.
                    filmed_at = getattr(frame, "observed_at", None)
                    confidence = self.observe(frame.persons, filmed_at if filmed_at is not None else now)
                    if confidence is not None:
                        self.on_gesture(confidence, datetime.now(timezone.utc))
                if not self._stop.wait(2.0):
                    self._set_status("reconnecting", "Reconectando el detector a la cámara")
            except PoseDetectorUnavailable as error:
                self._set_status("unavailable", str(error))
                return
            except Exception as error:  # the stream must recover without killing the agent
                self._set_status("error", f"Detector de pose: {error}")
                if self._stop.wait(3.0):
                    return
