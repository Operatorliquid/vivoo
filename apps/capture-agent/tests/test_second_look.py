"""Doubtful gestures are judged again in the full-quality recording."""
from datetime import datetime, timezone
import io
import os
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")  # the second look works on decoded pictures

from inference.monitor import GestureMonitor  # noqa: E402
from inference.second_look import (  # noqa: E402
    AFTER_SECONDS, BEFORE_SECONDS, Doubt, SecondLook, build_command, crop_square, segments_for,
)
from inference.yolo_pose import PoseFrameBuilder, PosePerson, RawPerson  # noqa: E402

from test_bursty_feed import pose  # noqa: E402
from test_gesture_engine import person  # noqa: E402


def test_the_examined_square_follows_the_player_and_stays_inside_the_picture() -> None:
    side, left, top = crop_square((0.5, 0.18), 0.15, 3840, 2160)     # a far player, top centre
    assert side == 972 and left == 1434 and top == 0
    assert crop_square((0.99, 0.99), 0.1, 3840, 2160) == (648, 3192, 1512)   # corner: clamped
    assert crop_square((0.5, 0.5), 0.9, 3840, 2160)[0] == 1280              # a near player: capped
    assert crop_square((0.5, 0.5), 0.3, 1280, 720)[0] == 648                # a small recording


def test_segments_covering_the_moment_are_found_with_the_offset_into_the_first() -> None:
    closed = [(Path(f"segment-{index:06d}.ts"), 1000.0 + 5 * (index + 1)) for index in range(6)]   # 1000-1030
    paths, offset = segments_for(closed, 1012.8, 1017.4, 5.0)
    assert [path.name for path in paths] == ["segment-000002.ts", "segment-000003.ts"]
    assert abs(offset - 2.8) < 0.01
    assert segments_for(closed, 1040.0, 1044.0, 5.0) is None           # not recorded (yet)
    # After a pause in the recording the previous segment says nothing about where this one began.
    gappy = [(Path("a.ts"), 1005.0), (Path("b.ts"), 1100.0)]
    paths, offset = segments_for(gappy, 1096.0, 1099.0, 5.0)
    assert [path.name for path in paths] == ["b.ts"] and abs(offset - 1.0) < 0.01


def test_the_recording_is_read_by_frame_count_and_cut_to_the_square() -> None:
    command = build_command(Path("list.txt"), 2.8, 58, 972, 1434, 0)
    assert command[command.index("-ss") + 1] == "2.80" and command.index("-ss") < command.index("-i")
    assert command[command.index("-vf") + 1] == "select='not(mod(n\\,2))',crop=972:972:1434:0"
    assert command[command.index("-fps_mode") + 1] == "passthrough"
    assert command[command.index("-frames:v") + 1] == "58"


class FakeLook:
    def __init__(self) -> None:
        self.requests: list[tuple] = []
        self.settled: list[tuple] = []
        self.running = False

    def request(self, center, body_height_ratio, at) -> bool:
        self.requests.append((center, body_height_ratio, at))
        return True

    def settle(self, at, window) -> None:
        self.settled.append((at, window))

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False


def seen(raised: bool = False, maybe: bool = False, x: float = 0.5) -> PosePerson:
    base = person(x, 0.2, raised or maybe)
    return PosePerson(
        raised, base.confidence, True, base.body_height_ratio, base.left_wrist, base.right_wrist,
        base.local_motion_score, base.center, False, raised or maybe,
    )


def monitor_with_look() -> tuple[GestureMonitor, FakeLook, list]:
    made: list = []
    monitor = GestureMonitor(
        None, lambda confidence, at: made.append((confidence, at)), lambda *_: None,  # type: ignore[arg-type]
        hold_seconds=0.5, minimum_positive_ratio=0.75,
    )
    look = FakeLook()
    monitor.attach_second_look(look)
    return monitor, look, made


def feed(monitor: GestureMonitor, frames_seen: list[list[PosePerson]], start: float, fps: float = 13.0) -> list[float]:
    return [
        start + index / fps for index, persons in enumerate(frames_seen)
        if monitor.observe(persons, start + index / fps) is not None
    ]


def test_flickering_arms_ask_for_a_second_look_once() -> None:
    monitor, look, _made = monitor_with_look()
    now = time.monotonic()
    rest, doubtful, clear = [seen()], [seen(maybe=True)], [seen(raised=True)]
    # A far player: the arms pass the rule in two frames out of seven.
    flicker = [rest] * 4 + [clear, doubtful, doubtful, rest, doubtful, clear, doubtful] + [rest] * 10
    assert feed(monitor, flicker, now - 3.0) == []
    assert len(look.requests) == 1
    center, body_height, at = look.requests[0]
    assert abs(center[0] - 0.5) < 0.01 and 0.1 < body_height < 0.4
    assert abs(at - (time.time() - 3.0 + 7 / 13)) < 0.6          # the time of day of the doubt
    assert look.settled == []
    # One lone doubtful frame is not worth it.
    monitor, look, _made = monitor_with_look()
    feed(monitor, [rest] * 4 + [doubtful] + [rest] * 10, time.monotonic())
    assert look.requests == []


def test_a_clear_gesture_needs_no_second_look() -> None:
    monitor, look, _made = monitor_with_look()
    now = time.monotonic()
    clear = [[seen()]] * 4 + [[seen(raised=True)]] * 10 + [[seen()]] * 6
    assert len(feed(monitor, clear, now - 2.0)) == 1
    assert len(look.settled) == 1 and look.settled[0][1] == 20.0  # a doubt this close is the same celebration
    # The doubt came first (a quarter of a second in); the highlight settles it.
    assert len(look.requests) <= 1
    if look.requests:
        assert abs(look.requests[0][2] - look.settled[0][0]) < 5.0


def test_a_confirmed_doubt_becomes_a_highlight_dated_at_the_doubt() -> None:
    monitor, _look, made = monitor_with_look()
    doubt_at = time.time() - 30.0
    monitor.confirm(0.93, doubt_at)
    assert len(made) == 1 and made[0][0] == 0.93
    assert abs(made[0][1].timestamp() - doubt_at) < 0.01 and made[0][1].tzinfo == timezone.utc
    monitor.confirm(0.9, doubt_at + 2.0)                          # same celebration
    monitor.confirm(0.9, doubt_at + 14.0)                         # arms up again a little later: still the same one
    assert len(made) == 1
    # A gesture the live rules catch right now still counts: it is another point, half a minute later.
    clear = [[seen()]] * 4 + [[seen(raised=True)]] * 10
    assert len(feed(monitor, clear, time.monotonic() - 1.0)) == 1
    # ...and a late confirmation of that same moment does not repeat it.
    monitor.confirm(0.9, time.time() - 0.5)
    assert len(made) == 1


def test_starting_and_stopping_the_monitor_does_the_same_to_the_second_look() -> None:
    monitor, look, _made = monitor_with_look()
    monitor.stop()
    assert not look.running
    assert isinstance(monitor.fresh_rules(), GestureMonitor) and monitor.fresh_rules().second_look is None


class FakeDetector:
    """Stands in for the pose model: arms up in the frames it is told to."""

    image_size = 960

    def __init__(self, raised_frames: range, shift: float = 120.0) -> None:
        self.raised_frames = raised_frames
        self.shift = shift
        self.calls = 0
        self.sizes: list[int] = []

    def _load_model(self):
        return object()

    def new_builder(self) -> PoseFrameBuilder:
        return PoseFrameBuilder(
            0.25, (0.0, 0.0, 1.0, 1.0), 0.03, 0.30, max_arm_asymmetry_ratio=0.45, min_wrist_height_ratio=0.55,
        )

    def _predict(self, _model, frame, _x, _y, image_size):
        index, self.calls = self.calls, self.calls + 1
        self.sizes.append(image_size)
        points = pose(0.8, 1.2) if index in self.raised_frames else pose(-0.6, 0.5)
        shifted = [[x + self.shift, y + self.shift, score] for x, y, score in points]
        return [RawPerson(shifted, (0, 0, 1, 1), 0.9)]


class FakeProcess:
    def __init__(self, frames: int, side: int) -> None:
        rng = np.random.default_rng(7)
        self.stdout = io.BytesIO(b"".join(
            rng.integers(0, 255, (side, side, 3), dtype=np.uint8).tobytes() for _ in range(frames)
        ))

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self) -> None:
        pass


def recording(tmp_path: Path, now: float, count: int = 5) -> list[Path]:
    """Five-second segments, the last one still open, finished up to ``now``."""
    paths = []
    for index in range(count):
        path = tmp_path / f"segment-{index:06d}.ts"
        path.write_bytes(b"ts")
        finished = now - 5.0 * (count - 2 - index)       # the one before last was finished now
        os.utime(path, (finished, finished))
        paths.append(path)
    return paths


def second_look(tmp_path: Path, detector: FakeDetector, confirmed: list, now: float) -> tuple[SecondLook, list]:
    commands: list[list[str]] = []
    paths = recording(tmp_path, now)

    def popen(command, **_kwargs):
        commands.append(command)
        cut = int(command[command.index("-vf") + 1].split("crop=")[1].split(":")[0])
        return FakeProcess(int(command[command.index("-frames:v") + 1]), cut)

    class Probe:
        stdout = "3840x2160\n"

    rules = GestureMonitor(None, lambda *_: None, lambda *_: None, hold_seconds=0.5, minimum_positive_ratio=0.75)  # type: ignore[arg-type]
    look = SecondLook(
        detector, lambda: paths, rules.fresh_rules, lambda confidence, at: confirmed.append((confidence, at)),
        popen=popen, runner=lambda *_a, **_k: Probe(),
    )
    return look, commands


def test_a_real_gesture_is_confirmed_on_the_recording(tmp_path: Path) -> None:
    now = time.time()
    confirmed: list = []
    detector = FakeDetector(range(20, 34))               # arms up from 1.6 s to 2.7 s of the window
    look, commands = second_look(tmp_path, detector, confirmed, now)
    doubt = Doubt((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)
    confidence = look.examine(doubt)
    assert confidence is not None and confidence > 0.8
    assert look.examined == 1 and detector.sizes[0] == 648            # the square, not enlarged
    command = commands[0]
    assert command[command.index("-vf") + 1].endswith("crop=648:648:1596:64")
    assert abs(int(command[command.index("-frames:v") + 1]) - (BEFORE_SECONDS + AFTER_SECONDS) / 0.08) <= 1
    assert not (tmp_path / "second-look.txt").exists()                # the list is cleaned up
    assert detector.calls < 40                                        # stops as soon as it is sure


def test_a_shot_is_not_confirmed_and_another_player_does_not_count(tmp_path: Path) -> None:
    now = time.time()
    confirmed: list = []
    brief = FakeDetector(range(20, 23))                  # both arms up for a quarter of a second
    look, _commands = second_look(tmp_path, brief, confirmed, now)
    assert look.examine(Doubt((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)) is None
    # Raised arms, but by somebody at the corner of the square: not the player in doubt.
    other = FakeDetector(range(20, 40), shift=420.0)
    look, _commands = second_look(tmp_path, other, confirmed, now)
    assert look.examine(Doubt((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)) is None
    assert confirmed == []


def test_doubts_wait_in_line_and_a_highlight_clears_them(tmp_path: Path) -> None:
    from inference.second_look import PENDING

    now = time.time()
    look, commands = second_look(tmp_path, FakeDetector(range(0)), [], now)
    # A burst of gestures: a dozen doubts wait their turn (with three, the fourth was lost for good).
    assert PENDING >= 12
    assert all(look.request((0.5, 0.2), 0.1, now - 100 + 8 * index) for index in range(PENDING))
    assert look.request((0.5, 0.2), 0.1, now) is False and look.skipped == 1     # the line is full
    look.settle(now - 100.0, 5.0)                                                  # a highlight was made at the first one
    assert look.stats()["skipped"] == 2 and look.stats()["requested"] == PENDING + 1
    look.settle(now - 9.0, 5.0)
    # A doubt already settled is not examined either.
    assert look.examine(Doubt((0.5, 0.2), 0.1, now - 8.0)) is None and commands == []
    # Nor one the recording does not hold.
    assert look.examine(Doubt((0.5, 0.2), 0.1, now - 500.0)) is None and commands == []


def test_background_thread_confirms_and_survives_errors(tmp_path: Path) -> None:
    now = time.time()
    confirmed: list = []
    look, _commands = second_look(tmp_path, FakeDetector(range(20, 34)), confirmed, now)
    look.start()
    try:
        look.request((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)
        deadline = time.time() + 5
        while not confirmed and time.time() < deadline:
            time.sleep(0.05)
        assert len(confirmed) == 1 and look.stats()["confirmed"] == 1
        look.detector = None                                   # breaks the next examination
        look.request((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)
        deadline = time.time() + 5
        while not look.last_error and time.time() < deadline:
            time.sleep(0.05)
        assert look.last_error and look._thread.is_alive()     # type: ignore[union-attr]
        # Stopped and started again at once (the detector moved to another stream): it keeps working.
        look.detector = FakeDetector(range(20, 34))
        look.stop()
        look.start()
        look.request((0.5, 0.18), 0.1, now - AFTER_SECONDS - 1.0)
        deadline = time.time() + 5
        while len(confirmed) < 2 and time.time() < deadline:
            time.sleep(0.05)
        assert len(confirmed) == 2
    finally:
        look.stop()


def test_the_second_look_asks_for_longer_holds_than_live() -> None:
    from inference.monitor import GestureMonitor

    live = GestureMonitor(None, lambda *_: None, lambda *_: None, hold_seconds=0.5, open_hold_seconds=0.35,
                          second_look_hold_seconds=0.7, second_look_open_hold_seconds=0.5)
    rules = live.fresh_rules()
    assert (live.hold_seconds, live.open_hold_seconds) == (0.5, 0.35)        # live is untouched
    assert (rules.hold_seconds, rules.open_hold_seconds) == (0.7, 0.5)

    # never less than live, and no open-arms rule in the second look when live has none
    same = GestureMonitor(None, lambda *_: None, lambda *_: None, hold_seconds=1.0, open_hold_seconds=0.0,
                          second_look_hold_seconds=0.7, second_look_open_hold_seconds=0.5).fresh_rules()
    assert same.hold_seconds == 1.0 and same._open_engine is None


def test_a_confirmed_gesture_inside_an_existing_highlight_makes_no_second_one() -> None:
    import time as clock
    from inference.monitor import GestureMonitor

    made: list[float] = []
    monitor = GestureMonitor(None, lambda confidence, at: made.append(confidence), lambda *_: None, hold_seconds=0.5)
    now = clock.time()
    monitor._last_gesture_at = clock.monotonic() - 20          # a live highlight, 20 s ago

    monitor.confirm(0.9, now - 15)      # another player, 5 s after it: already in that clip
    monitor.confirm(0.9, now - 30)      # 10 s before it: in that clip too
    assert made == []
    monitor.confirm(0.95, now - 45)     # 25 s before it: its own point, its own highlight
    assert made == [0.95]


def test_arms_up_again_within_twenty_seconds_is_the_same_celebration() -> None:
    """Two gestures a few seconds apart made two nearly identical videos."""
    monitor, look, _made = monitor_with_look()
    start = time.monotonic() - 60.0
    rest, up = [[seen()]] * 4, [[seen(raised=True)]] * 10
    assert len(feed(monitor, rest + up, start)) == 1                      # the point is celebrated
    assert feed(monitor, rest + up, start + 10.0) == []                   # arms up again 10 s later: no second video
    assert feed(monitor, rest + up, start + 18.0) == []
    assert len(feed(monitor, rest + up, start + 26.0)) == 1               # another point: it counts
    # and no doubt is sent to the second look during a celebration either
    monitor, look, _made = monitor_with_look()
    assert len(feed(monitor, rest + up, start)) == 1
    asked = len(look.requests)                    # the doubt raised before the gesture completed, if any
    doubtful = [[seen(maybe=True)]] * 6
    feed(monitor, rest + doubtful, start + 6.0)
    assert len(look.requests) == asked


def test_doubts_left_waiting_are_kept_for_the_match_that_ends(tmp_path: Path) -> None:
    now = time.time()
    look, _commands = second_look(tmp_path, FakeDetector(range(0)), [], now)
    look.request((0.5, 0.2), 0.1, now - 20.0)
    look.request((0.4, 0.2), 0.1, now - 50.0)
    look.stop()                                           # the match ends: they used to be thrown away here
    taken = look.take_pending()
    assert [round(now - doubt.at) for doubt in taken] == [50, 20]         # oldest first
    assert look.take_pending() == []


def test_a_finished_match_is_looked_at_whole_without_waiting(tmp_path: Path) -> None:
    now = time.time()
    confirmed: list = []
    look, commands = second_look(tmp_path, FakeDetector(range(20, 34)), confirmed, now)
    # A gesture in the last seconds of the match: on a live recording the look would wait
    # for the next segment to close; a finished one has no next segment.
    late = Doubt((0.5, 0.18), 0.1, now - 1.0)
    look.finished = True
    started = time.time()
    confidence = look.examine(late)
    assert time.time() - started < 3.0
    assert commands, "the last segment of a finished match is examined too"
    assert confidence is None or confidence > 0.5
