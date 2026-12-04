"""Frames that reach the computer in bursts must not blind the detector."""
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from camera import frames
from camera.frames import FramePacer, FrameQueue, _drain_frames, decode_stride
from inference.engine import GestureEngine

from test_gesture_engine import gesture, person, play


def bursty_arrivals(seconds: int = 12, rate: int = 25) -> list[float]:
    """15 frames on time, a 0.4 s silence, then the last 10 of each second at once."""
    arrivals = []
    for index in range(seconds * rate):
        position = index % rate
        arrivals.append(index / rate if position < 15 else (index // rate * rate + rate - 1) / rate)
    return arrivals


def test_burst_frames_are_spread_over_the_time_they_were_filmed_in() -> None:
    pacer = FramePacer(15)
    filmed = [pacer.filmed_at(100.0 + arrival) for arrival in bursty_arrivals()]
    steps = [later - earlier for earlier, later in zip(filmed[100:], filmed[101:])]
    assert 0.032 <= min(steps) and max(steps) <= 0.050   # arrivals jump from 0 to 400 ms
    assert abs((filmed[-1] - filmed[100]) - (len(filmed) - 101) / 25) < 0.3   # no drift
    stats = pacer.take_stats()
    assert stats["burst_share"] > 0.3 and stats["longest_gap_ms"] >= 380
    assert 23.5 <= stats["camera_fps"] <= 26.5
    assert pacer.take_stats()["frames"] == 0


def test_a_steady_feed_is_left_as_it_is_and_a_real_silence_is_kept() -> None:
    pacer = FramePacer(15)
    filmed = [pacer.filmed_at(index / 25) for index in range(100)]
    assert all(abs(value - index / 25) < 0.02 for index, value in enumerate(filmed))
    after = pacer.filmed_at(99 / 25 + 5.0)   # the camera was gone for five seconds
    assert abs(after - (99 / 25 + 5.0)) < 0.001


def test_frames_are_thinned_by_filming_time_not_by_arrival() -> None:
    pacer = FramePacer(15)
    kept = [
        filmed for filmed in (pacer.filmed_at(arrival) for arrival in bursty_arrivals(seconds=10))
        if pacer.wanted(filmed)
    ]
    assert 140 <= len(kept) <= 155                    # 15 per second for ten seconds
    gaps = [later - earlier for earlier, later in zip(kept[30:], kept[31:])]
    assert max(gaps) < 0.11                           # no blind half second in the bursts


def test_any_camera_rate_is_learnt_within_a_second_or_two() -> None:
    for rate in (15, 20, 30):
        pacer = FramePacer(15)
        filmed = [pacer.filmed_at(index / rate) for index in range(rate * 6)]
        steps = [later - earlier for earlier, later in zip(filmed[rate * 3:], filmed[rate * 3 + 1:])]
        assert max(abs(step - 1 / rate) for step in steps) < 0.004, rate
        assert abs(filmed[-1] - (rate * 6 - 1) / rate) < 0.05, rate


def test_stride_keeps_more_frames_than_the_detector_asks_for() -> None:
    assert decode_stride(15) == 1 and decode_stride(8) == 2 and decode_stride(5) == 3


def test_the_waiting_line_keeps_a_burst_and_gives_way_from_the_oldest() -> None:
    line = FrameQueue(3)
    for index in range(5):
        line.put(f"frame-{index}", float(index))
    assert line.dropped == 2
    assert [line.take(0.01) for _ in range(3)] == [("frame-2", 2.0), ("frame-3", 3.0), ("frame-4", 4.0)]
    assert line.take(0.01) is None
    line.finish()
    assert line.finished


def test_reader_stamps_and_queues_every_wanted_frame_of_a_burst() -> None:
    arrivals = iter(bursty_arrivals(seconds=4))
    clock_values: list[float] = []

    def clock() -> float:
        clock_values.append(next(arrivals))
        return clock_values[-1]

    source = iter(range(100))
    line = FrameQueue(200)
    seen: list[object] = []
    _drain_frames(lambda: next(source, None), line, threading.Event(), seen.append, FramePacer(15), clock)
    queued = []
    while (item := line.take(0.01)) is not None:
        queued.append(item)
    assert line.finished and 55 <= len(queued) <= 64          # 15 of every 25
    assert seen == [frame for frame, _ in queued]             # the live view shows the same frames
    stamps = [filmed for _, filmed in queued]
    assert stamps == sorted(stamps)


def test_live_sources_pick_frames_by_count_and_files_by_time(monkeypatch) -> None:
    pytest.importorskip("numpy")
    commands: list[list[str]] = []

    class Process:
        stdout = None

        def poll(self):
            return 0

    monkeypatch.setattr(frames.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(frames.subprocess, "Popen", lambda command, **_k: commands.append(command) or Process())
    for source, fps in (("rtsp://relay/court", 5), ("rtsp://relay/court-sub", 15), ("match.mp4", 5)):
        with pytest.raises(OSError):
            list(frames.stream_bgr_frames(source, threading.Event(), width=2, height=2, fps=fps))
    main, sub, file = (command[command.index("-vf") + 1] for command in commands)
    assert main.startswith("select='not(mod(n\\,3))',") and "fps=" not in main
    assert sub == "scale=2:2"
    assert file == "fps=5,scale=2:2"
    assert commands[0][commands[0].index("-fps_mode") + 1] == "passthrough"
    assert "-fps_mode" not in commands[2]


def test_a_gesture_seen_through_a_burst_still_counts_as_held() -> None:
    """Six frames of raised arms that arrived at once are half a second of gesture."""
    pacer = FramePacer(15)
    for index in range(200):                      # the pacer learns the camera's pace
        pacer.filmed_at(index / 25)
    start = 200 / 25
    engine = GestureEngine(hold_seconds=0.5, minimum_positive_ratio=0.75, merge_window_seconds=0.0)
    fired = []
    frames_seen = [[person(0.5, 0.5, False)]] * 5 + [[person(0.5, 0.5, True)]] * 16 + [[person(0.5, 0.5, False)]] * 4
    # The first five arrive on time; the gesture arrives in one burst 0.6 s late.
    for index, persons in enumerate(frames_seen):
        arrival = start + (index / 25 if index < 5 else 0.8 + index * 0.0005)
        filmed = pacer.filmed_at(arrival)
        if engine.update(persons, filmed) is not None:
            fired.append(filmed)
    assert len(fired) == 1
    # Timed by arrival, the same frames span 8 ms and never reach the hold time.
    by_arrival = GestureEngine(hold_seconds=0.5, minimum_positive_ratio=0.75, merge_window_seconds=0.0)
    assert not any(
        by_arrival.update(persons, start + (index / 25 if index < 5 else 0.8 + index * 0.0005)) is not None
        for index, persons in enumerate(frames_seen)
    )


def test_raised_arms_that_fall_short_are_noted_with_the_reason() -> None:
    engine = GestureEngine(hold_seconds=1.0)
    assert play(engine, gesture(0.5, 0.5, frames=4) + [[person(0.5, 0.5, False)]] * 6) == []
    assert [item["reason"] for item in engine.near_misses] == ["short"]
    assert engine.near_misses[0]["seconds"] == pytest.approx(0.6, abs=0.05)
    still = GestureEngine(hold_seconds=0.5, minimum_local_motion=0.2)
    assert play(still, gesture(0.5, 0.5, frames=8, motion=0.01) + [[person(0.5, 0.5, False)]] * 6) == []
    assert [item["reason"] for item in still.near_misses] == ["still"]
    # A highlight is not a near miss, and neither is a lone detection.
    fired = GestureEngine(hold_seconds=0.5)
    assert len(play(fired, gesture(0.5, 0.5, frames=8) + [[person(0.5, 0.5, False)]] * 8)) == 1
    assert play(fired, gesture(0.2, 0.2, frames=1) + [[person(0.2, 0.2, False)]] * 8, start=20.0) == []
    assert not fired.near_misses


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg no está instalado")
def test_a_file_played_as_a_camera_delivers_timed_frames(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    video = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x36:d=2:r=25",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    started = time.monotonic()
    items = list(frames.stream_timed_frames(str(video), threading.Event(), width=64, height=36, fps=15, realtime=True))
    assert time.monotonic() - started >= 1.0             # paced like a camera, not as fast as it decodes
    assert 15 <= len(items) <= 34                         # about 15 of every 25 frames, 2 seconds
    stamps = [filmed for _, filmed in items]
    assert all(stamp is not None for stamp in stamps) and stamps == sorted(stamps)
    assert items[0][0].shape == (36, 64, 3)
    # As a plain file it is decoded frame by frame, without times.
    plain = list(frames.stream_timed_frames(str(video), threading.Event(), width=64, height=36, fps=5))
    assert len(plain) == 10 and plain[0][1] is None


# --- Second rule: arms wide open in a V ---------------------------------------

from inference.arms_up import assess_arms_up  # noqa: E402
from inference.monitor import GestureMonitor  # noqa: E402
from inference.yolo_pose import PosePerson  # noqa: E402


def pose(wrist_lift: float, wrist_spread: float, left_extra: float = 0.0) -> list[list[float]]:
    """A standing player 100 px of torso tall; lifts and spread in torso heights."""
    points = [[200.0, 200.0, 0.9] for _ in range(17)]
    points[5], points[6] = [180.0, 200.0, 0.9], [220.0, 200.0, 0.9]            # shoulders
    points[11], points[12] = [185.0, 300.0, 0.9], [215.0, 300.0, 0.9]          # hips
    half = wrist_spread * 100 / 2
    points[9] = [200.0 - half, 200.0 - (wrist_lift + left_extra) * 100, 0.9]   # wrists
    points[10] = [200.0 + half, 200.0 - wrist_lift * 100, 0.9]
    points[7] = [200.0 - half * 0.8, 200.0 - wrist_lift * 50, 0.9]             # elbows, halfway up
    points[8] = [200.0 + half * 0.8, 200.0 - wrist_lift * 50, 0.9]
    return points


RULE = dict(
    frame_size=(1280, 720), min_wrist_spread_ratio=0.30, max_arm_asymmetry_ratio=0.45, min_wrist_height_ratio=0.55,
    open_bent_height_ratio=0.35, open_bent_spread_ratio=1.0, open_high_spread_ratio=0.8,
)


def test_open_arms_are_told_apart_from_the_plain_gesture_and_from_shots() -> None:
    stretched_wide = assess_arms_up(pose(0.8, 1.2), 0.25, **RULE)
    assert stretched_wide.raised and stretched_wide.open_arms
    bent_wide = assess_arms_up(pose(0.42, 1.3), 0.25, **RULE)            # elbows out, wrists not that high
    assert not bent_wide.raised and bent_wide.open_arms
    stretched_narrow = assess_arms_up(pose(0.8, 0.4), 0.25, **RULE)      # the plain gesture only
    assert stretched_narrow.raised and not stretched_narrow.open_arms
    both_hands_on_the_racket = assess_arms_up(pose(0.8, 0.1), 0.25, **RULE)
    assert not both_hands_on_the_racket.raised and not both_hands_on_the_racket.open_arms
    one_arm_smash = assess_arms_up(pose(0.4, 1.3, left_extra=0.7), 0.25, **RULE)
    assert not one_arm_smash.open_arms                                    # arms at different heights
    barely_up = assess_arms_up(pose(0.2, 1.4), 0.25, **RULE)
    assert not barely_up.open_arms
    # Without its thresholds the second rule does not exist.
    assert not assess_arms_up(pose(0.42, 1.3), 0.25, frame_size=(1280, 720), min_wrist_height_ratio=0.55).open_arms


def open_person(raised: bool, open_arms: bool) -> PosePerson:
    base = person(0.5, 0.5, raised or open_arms)
    return PosePerson(
        raised, base.confidence, True, base.body_height_ratio, base.left_wrist, base.right_wrist,
        base.local_motion_score, base.center, open_arms,
    )


def watch(monitor: GestureMonitor, frames_seen: list[list[PosePerson]], fps: float = 13.0, start: float = 0.0) -> list[float]:
    return [
        round(start + index / fps, 2) for index, persons in enumerate(frames_seen)
        if monitor.observe(persons, start + index / fps) is not None
    ]


def rules(open_hold: float) -> GestureMonitor:
    return GestureMonitor(
        detector=None, on_gesture=lambda *_: None, on_status=lambda *_: None,  # type: ignore[arg-type]
        hold_seconds=0.5, minimum_positive_ratio=0.75, open_hold_seconds=open_hold,
    )


def test_wide_open_arms_need_a_shorter_hold_and_may_be_bent() -> None:
    rest = [[open_person(False, False)]]
    bent_celebration = rest * 4 + [[open_person(False, True)]] * 6 + rest * 6      # 0.38 s, bent arms
    assert watch(rules(0.0), bent_celebration) == []                               # the plain rule alone
    assert len(watch(rules(0.35), bent_celebration)) == 1
    quick_stretch = rest * 4 + [[open_person(True, True)]] * 6 + rest * 6          # 0.38 s, arms stretched
    assert watch(rules(0.0), quick_stretch) == [] and len(watch(rules(0.35), quick_stretch)) == 1
    jump_smash = rest * 4 + [[open_person(False, True)]] * 4 + rest * 6            # 0.23 s with both arms up
    assert watch(rules(0.35), jump_smash) == []
    narrow_short = rest * 4 + [[open_person(True, False)]] * 6 + rest * 6          # not open: still needs 0.5 s
    assert watch(rules(0.35), narrow_short) == []


def test_both_rules_on_one_celebration_make_one_highlight() -> None:
    monitor = rules(0.35)
    rest = [[open_person(False, False)]]
    long_celebration = rest * 4 + [[open_person(True, True)]] * 20 + rest * 8
    assert len(watch(monitor, long_celebration)) == 1
    assert len(watch(monitor, long_celebration, start=30.0)) == 1                  # a later one counts again
    # What the plain rule calls "too short" was a highlight by the other rule: not a near miss.
    quick = rules(0.35)
    watch(quick, rest * 4 + [[open_person(True, True)]] * 6 + rest * 20)
    assert quick.take_near_misses() == []
    assert rules(0.1).open_hold_seconds == 0.25 and rules(0.0)._open_engine is None
