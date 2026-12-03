from inference.engine import GestureEngine
from inference.yolo_pose import PosePerson


def person(
    x: float,
    y: float,
    raised: bool,
    motion: float = 0.12,
    height: float = 0.2,
    confidence: float = 0.9,
) -> PosePerson:
    wrist_y = y - height * 0.6 if raised else y + height * 0.1
    return PosePerson(
        raised=raised,
        confidence=confidence,
        inside_roi=True,
        body_height_ratio=height,
        left_wrist=(x - 0.03, wrist_y),
        right_wrist=(x + 0.03, wrist_y),
        local_motion_score=motion if raised else 0.0,
        center=(x, y),
    )


def play(engine: GestureEngine, frames: list[list[PosePerson]], start: float = 0.0, fps: float = 5.0) -> list[float]:
    triggers = []
    for index, persons in enumerate(frames):
        now = round(start + index / fps, 3)
        if engine.update(persons, now) is not None:
            triggers.append(now)
    return triggers


def gesture(x: float, y: float, frames: int = 8, **kwargs) -> list[list[PosePerson]]:
    return [[person(x, y, False)]] * 3 + [[person(x, y, True, **kwargs)]] * frames + [[person(x, y, False)]] * 5


def test_a_held_gesture_fires_once_and_a_second_one_needs_a_release() -> None:
    engine = GestureEngine(hold_seconds=1.0, merge_window_seconds=0.0)
    first = play(engine, gesture(0.5, 0.5, frames=15))
    assert len(first) == 1
    assert 1.5 <= first[0] <= 1.9  # 0.6 s neutral + 1.0 s hold
    second = play(engine, gesture(0.5, 0.5), start=10.0)
    assert len(second) == 1


def test_a_short_shot_never_reaches_the_hold_time() -> None:
    engine = GestureEngine(hold_seconds=1.0)
    assert play(engine, gesture(0.5, 0.5, frames=4)) == []


def test_identity_changes_and_duplicate_detections_do_not_reset_the_hold() -> None:
    engine = GestureEngine(hold_seconds=1.0)
    frames = [[person(0.5, 0.5, False)]] * 3
    for index in range(8):
        # The same player reported twice, slightly shifted, in changing order.
        pair = [person(0.5, 0.5, True), person(0.51, 0.49, True)]
        frames.append(pair if index % 2 else pair[::-1])
    assert len(play(engine, frames)) == 1


def test_one_player_holding_arms_up_does_not_block_another_player() -> None:
    engine = GestureEngine(hold_seconds=1.0, merge_window_seconds=5.0)
    near_static = person(0.3, 0.8, True, motion=0.0)  # raised from the first frame: never a gesture
    frames = [[near_static, person(0.7, 0.2, False, height=0.08)]] * 3
    frames += [[near_static, person(0.7, 0.2, True, height=0.08)]] * 8
    triggers = play(engine, frames)
    assert len(triggers) == 1


def test_simultaneous_celebrations_are_one_moment_but_later_ones_are_new() -> None:
    engine = GestureEngine(hold_seconds=1.0, merge_window_seconds=5.0)
    both = [[person(0.3, 0.6, False), person(0.7, 0.6, False)]] * 3
    both += [[person(0.3, 0.6, True), person(0.7, 0.6, True)]] * 8
    both += [[person(0.3, 0.6, False), person(0.7, 0.6, False)]] * 5
    assert len(play(engine, both)) == 1
    assert len(play(engine, gesture(0.7, 0.6), start=20.0)) == 1


def test_a_static_raised_pose_without_arm_movement_is_ignored() -> None:
    engine = GestureEngine(hold_seconds=1.0, minimum_local_motion=0.03)
    assert play(engine, [[person(0.5, 0.5, True, motion=0.005)]] * 20) == []


def test_arms_that_were_already_up_do_not_count_as_a_lift() -> None:
    engine = GestureEngine(hold_seconds=1.0, minimum_wrist_lift_ratio=0.10)
    # Wrists stay high; only the classifier flips (for example hands on the head).
    high = PosePerson(False, 0.9, True, 0.2, (0.47, 0.38), (0.53, 0.38), 0.0, (0.5, 0.5))
    frames = [[high]] * 3 + [[person(0.5, 0.5, True)]] * 8
    assert play(engine, frames) == []


def test_a_player_first_seen_with_arms_up_is_accepted_on_movement_alone() -> None:
    engine = GestureEngine(hold_seconds=1.0, minimum_local_motion=0.03)
    # Under the camera the body is only detected once the arms enter the picture.
    assert len(play(engine, [[]] * 3 + [[person(0.5, 0.95, True, height=0.08)]] * 8)) == 1


def test_dropped_frames_are_tolerated_but_a_real_release_restarts_the_hold() -> None:
    engine = GestureEngine(hold_seconds=1.0, max_positive_gap_seconds=0.9)
    up, down, none = [person(0.5, 0.5, True)], [person(0.5, 0.5, False)], []
    assert len(play(engine, [down] * 3 + [up, up, none, none, up, up, up, up])) == 1
    engine.reset()
    assert play(engine, [down] * 3 + [up, up, up] + [down] * 6 + [up, up, up]) == []


def test_gestures_work_at_low_frame_rates() -> None:
    engine = GestureEngine(hold_seconds=1.0)
    assert len(play(engine, gesture(0.5, 0.5, frames=5), fps=2.0)) == 1


def test_two_loose_detections_a_second_apart_are_not_a_held_gesture() -> None:
    # At about 2 frames per second a pose seen, lost and seen again used to
    # count as "held for a second".
    up, down = [person(0.5, 0.5, True)], [person(0.5, 0.5, False)]
    frames = [down] * 3 + [up, down, up, down, down]
    assert len(play(GestureEngine(hold_seconds=1.0), frames, fps=2.0)) == 1
    assert play(GestureEngine(hold_seconds=1.0, minimum_positive_ratio=0.75), frames, fps=2.0) == []
    held = [down] * 3 + [up, up, up, up, down]
    assert len(play(GestureEngine(hold_seconds=1.0, minimum_positive_ratio=0.75), held, fps=2.0)) == 1
