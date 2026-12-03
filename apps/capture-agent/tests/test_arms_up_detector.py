from inference.arms_up import assess_arms_up


def pose(left_wrist_y: float, right_wrist_y: float, confidence: float = 0.9):
    points = [[0.0, 0.0, confidence] for _ in range(17)]
    points[0] = [150.0, 120.0, confidence]
    points[5] = [100.0, 200.0, confidence]
    points[6] = [200.0, 200.0, confidence]
    points[7] = [105.0, 180.0, confidence]
    points[8] = [195.0, 180.0, confidence]
    points[9] = [100.0, left_wrist_y, confidence]
    points[10] = [200.0, right_wrist_y, confidence]
    points[11] = [115.0, 300.0, confidence]
    points[12] = [185.0, 300.0, confidence]
    points[15] = [120.0, 420.0, confidence]
    points[16] = [180.0, 420.0, confidence]
    return points


def test_requires_both_wrists_above_the_shoulders() -> None:
    assert assess_arms_up(pose(160.0, 160.0)).raised is True
    assert assess_arms_up(pose(160.0, 230.0)).raised is False
    assert assess_arms_up(pose(230.0, 230.0)).raised is False


def test_requires_a_visible_v_instead_of_smash_hands_together() -> None:
    intentional = pose(150.0, 150.0)
    smash = pose(150.0, 150.0)
    smash[9][0] = 148.0
    smash[10][0] = 152.0

    assert assess_arms_up(intentional).raised is True
    assessment = assess_arms_up(smash)
    assert assessment.raised is False
    assert assessment.wrist_spread_ratio < 0.45


def test_rejects_low_confidence_keypoints() -> None:
    assessment = assess_arms_up(pose(150.0, 150.0, confidence=0.2))
    assert assessment.raised is False
    assert assessment.confidence == 0.2


def test_rejects_pose_outside_roi_or_too_small() -> None:
    outside = assess_arms_up(
        pose(150.0, 150.0),
        frame_size=(640, 480),
        roi=(0.4, 0.0, 1.0, 1.0),
        min_person_height_ratio=0.1,
    )
    assert outside.raised is False
    assert outside.inside_roi is False

    small = [[point[0] * 0.05, point[1] * 0.05, point[2]] for point in pose(150.0, 150.0)]
    assessment = assess_arms_up(small, frame_size=(640, 480), min_person_height_ratio=0.1)
    assert assessment.raised is False
    assert assessment.body_height_ratio < 0.1


def test_accepts_a_player_cut_by_the_picture_edge_when_arms_are_clear() -> None:
    cut = pose(150.0, 150.0)
    cut[5][2] = cut[6][2] = 0.15  # shoulders half out of the picture
    assert assess_arms_up(cut, 0.25, shoulder_confidence_factor=1.0).raised is False
    assert assess_arms_up(cut, 0.25, shoulder_confidence_factor=0.5).raised is True
    cut[9][2] = 0.15  # a wrist the model is unsure about is never accepted
    assert assess_arms_up(cut, 0.25, shoulder_confidence_factor=0.5).raised is False


def test_rejects_the_asymmetric_arms_of_a_smash() -> None:
    celebration = pose(110.0, 120.0)
    celebration[7][1] = celebration[8][1] = 165.0
    smash = pose(80.0, 150.0)  # one arm pointing at the ball...
    smash[7][1] = 130.0
    smash[8][1] = 196.0  # ...the racket arm cocked at shoulder height

    assert assess_arms_up(celebration, max_arm_asymmetry_ratio=0.45).raised is True
    rejected = assess_arms_up(smash, max_arm_asymmetry_ratio=0.45)
    assert rejected.raised is False
    assert rejected.arm_asymmetry_ratio > 0.45
    assert assess_arms_up(smash).raised is True  # the check is opt-in for old configurations


def test_hands_resting_on_the_head_are_not_the_gesture() -> None:
    # Torso is 100 px tall: wrists 45 px above the shoulders are at head
    # height (hands on the head, fixing the hair, preparing an overhead shot).
    on_the_head = pose(155.0, 155.0)
    stretched = pose(120.0, 120.0)
    assert assess_arms_up(on_the_head, min_wrist_height_ratio=0.55).raised is False
    assert assess_arms_up(stretched, min_wrist_height_ratio=0.55).raised is True
    # Without the requirement the old behaviour is kept.
    assert assess_arms_up(on_the_head).raised is True
