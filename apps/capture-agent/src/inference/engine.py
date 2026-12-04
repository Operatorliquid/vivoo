from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from math import hypot
from statistics import median

from inference.yolo_pose import PosePerson


@dataclass
class _Run:
    """One continuous arms-up pose at one place on the court."""

    started_at: float
    last_seen_at: float
    center: tuple[float, float]
    radius: float
    lift: float | None
    motion_peak: float = 0.0
    fired: bool = False
    frames: int = 0
    positives: int = 0
    confidences: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class _Snapshot:
    observed_at: float
    center: tuple[float, float]
    left_wrist: tuple[float, float]
    right_wrist: tuple[float, float]
    body_height_ratio: float


class GestureEngine:
    """Turns per-frame pose observations into intentional highlight gestures.

    Gestures are followed by *place*, not by tracker identity: a raised pose is
    a "run" anchored where the player stands. Players crossing, duplicate
    detections or a tracker that renumbers somebody mid-gesture no longer reset
    the hold, and one player's arms never block another player's gesture.

    A run becomes a highlight when it (1) lasts ``hold_seconds``, (2) started
    with real arm movement, and (3) the arms came up from a lower position
    whenever the player was visible beforehand. Each run fires once; gestures
    by several players within ``merge_window_seconds`` are the same moment of
    the match and produce a single highlight.

    The engine is pure (no threads, no clock): the monitor feeds it live frames
    and the evaluation tools replay recorded matches through the same code.
    """

    ONSET_SECONDS = 1.5
    HISTORY_SECONDS = 2.5

    def __init__(
        self,
        hold_seconds: float = 1.2,
        cooldown_seconds: float = 0.0,
        release_seconds: float = 0.75,
        minimum_wrist_lift_ratio: float = 0.15,
        minimum_local_motion: float = 0.10,
        max_positive_gap_seconds: float = 0.9,
        merge_window_seconds: float = 5.0,
        minimum_positive_ratio: float = 0.0,
    ) -> None:
        self.hold_seconds = max(0.1, hold_seconds)
        self.release_seconds = max(0.1, release_seconds)
        self.minimum_wrist_lift_ratio = max(0.0, minimum_wrist_lift_ratio)
        self.minimum_local_motion = max(0.0, minimum_local_motion)
        self.max_positive_gap_seconds = max(0.1, max_positive_gap_seconds)
        self.merge_window_seconds = max(0.0, cooldown_seconds, merge_window_seconds)
        # Share of the frames analysed during the hold in which the pose must
        # be seen. Without it, two loose detections a second apart counted as
        # a held gesture when the detector runs at few frames per second.
        self.minimum_positive_ratio = max(0.0, min(1.0, minimum_positive_ratio))
        self.reset()

    def reset(self) -> None:
        self._runs: list[_Run] = []
        self._history: deque[_Snapshot] = deque()
        self._last_fired_at: float | None = None
        # Raised arms that did not become a highlight, and why. They are only
        # reported: reviewing them against a match tells whether the rule is
        # losing real gestures.
        self.near_misses: deque[dict[str, object]] = deque(maxlen=20)
        # Place (centre, body height) of the run that last completed.
        self.last_fired_place: tuple[tuple[float, float], float] | None = None

    def _near_miss(self, run: _Run) -> None:
        seconds = run.last_seen_at - run.started_at
        if run.positives < 2 or seconds < 0.15:
            return  # a lone detection is noise, not an attempt
        if seconds < self.hold_seconds:
            reason = "short"
        elif run.motion_peak < self.minimum_local_motion:
            reason = "still"
        elif run.lift is not None and run.lift < self.minimum_wrist_lift_ratio:
            reason = "no_lift"
        else:
            reason = "intermittent"
        self.near_misses.append({
            "at": run.last_seen_at, "seconds": round(seconds, 2), "reason": reason,
            "seen": run.positives, "frames": run.frames,
        })

    @staticmethod
    def _radius(person: PosePerson) -> float:
        return max(0.05, min(0.25, person.body_height_ratio * 0.7))

    def _lift_before(self, person: PosePerson, now: float) -> float | None:
        """How far both wrists rose compared with the same player moments ago."""
        if person.center is None or person.left_wrist is None or person.right_wrist is None:
            return None
        radius = self._radius(person)
        best: float | None = None
        for snapshot in self._history:
            if now - snapshot.observed_at > self.HISTORY_SECONDS:
                continue
            if hypot(snapshot.center[0] - person.center[0], snapshot.center[1] - person.center[1]) > radius:
                continue
            lift = min(
                snapshot.left_wrist[1] - person.left_wrist[1],
                snapshot.right_wrist[1] - person.right_wrist[1],
            ) / max(person.body_height_ratio, snapshot.body_height_ratio, 0.05)
            best = lift if best is None else max(best, lift)
        return best

    def update(self, persons: Iterable[PosePerson], now: float) -> float | None:
        """Return the gesture confidence when this frame completes a gesture."""
        persons = [person for person in persons if person.center is not None]
        while self._history and now - self._history[0].observed_at > self.HISTORY_SECONDS:
            self._history.popleft()

        for run in self._runs:
            run.frames += 1
        seen: set[int] = set()
        for person in persons:
            if not person.raised:
                continue
            run = min(
                (
                    candidate for candidate in self._runs
                    if hypot(candidate.center[0] - person.center[0], candidate.center[1] - person.center[1])
                    <= max(candidate.radius, self._radius(person))
                ),
                key=lambda candidate: hypot(candidate.center[0] - person.center[0], candidate.center[1] - person.center[1]),
                default=None,
            )
            if run is None:
                run = _Run(now, now, person.center, self._radius(person), self._lift_before(person, now), frames=1)
                self._runs.append(run)
            elif now - run.started_at <= self.ONSET_SECONDS:
                lift = self._lift_before(person, now)
                if lift is not None:
                    run.lift = lift if run.lift is None else max(run.lift, lift)
            if id(run) not in seen:
                seen.add(id(run))
                run.positives += 1
            run.last_seen_at = now
            run.center = person.center
            run.radius = self._radius(person)
            run.confidences.append(person.confidence)
            run.confidences = run.confidences[-30:]
            if now - run.started_at <= self.ONSET_SECONDS:
                run.motion_peak = max(run.motion_peak, person.local_motion_score)

        for person in persons:
            if person.raised or person.left_wrist is None or person.right_wrist is None:
                continue
            self._history.append(
                _Snapshot(now, person.center, person.left_wrist, person.right_wrist, person.body_height_ratio)
            )

        triggered: list[float] = []
        for run in list(self._runs):
            idle = now - run.last_seen_at
            if idle > (self.release_seconds if run.fired else self.max_positive_gap_seconds):
                self._runs.remove(run)
                if not run.fired:
                    self._near_miss(run)
                continue
            if run.fired or idle > 0 or now - run.started_at < self.hold_seconds:
                continue
            if run.motion_peak < self.minimum_local_motion:
                continue
            if run.lift is not None and run.lift < self.minimum_wrist_lift_ratio:
                continue
            if run.positives < self.minimum_positive_ratio * run.frames:
                continue
            run.fired = True
            self.last_fired_place = (run.center, run.radius / 0.7)
            triggered.append(float(median(run.confidences)))

        if not triggered:
            return None
        if self._last_fired_at is not None and now - self._last_fired_at < self.merge_window_seconds:
            return None
        self._last_fired_at = now
        return max(triggered)
