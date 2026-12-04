from __future__ import annotations

from dataclasses import dataclass


LEFT_SHOULDER = 5
RIGHT_SHOULDER = 6
LEFT_ELBOW = 7
RIGHT_ELBOW = 8
LEFT_WRIST = 9
RIGHT_WRIST = 10
LEFT_HIP = 11
RIGHT_HIP = 12


@dataclass(frozen=True)
class PoseAssessment:
    raised: bool
    confidence: float
    center: tuple[float, float] | None = None
    body_height_ratio: float = 0.0
    inside_roi: bool = True
    left_wrist: tuple[float, float] | None = None
    right_wrist: tuple[float, float] | None = None
    wrist_spread_ratio: float = 0.0
    arm_asymmetry_ratio: float = 0.0
    # Arms wide open in a clear V: a pose so unlike a shot that it may be held
    # for less time, and with the arms somewhat bent (see ``open_bent_*``).
    open_arms: bool = False


def assess_arms_up(
    keypoints: list[list[float]] | tuple[tuple[float, ...], ...],
    min_keypoint_confidence: float = 0.35,
    *,
    frame_size: tuple[int, int] | None = None,
    roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    min_person_height_ratio: float = 0.0,
    min_wrist_spread_ratio: float = 0.45,
    min_elbow_lift_ratio: float = -0.22,
    shoulder_confidence_factor: float = 1.0,
    max_arm_asymmetry_ratio: float = 0.0,
    min_wrist_height_ratio: float = 0.0,
    open_bent_height_ratio: float = 0.0,
    open_bent_spread_ratio: float = 0.0,
    open_high_spread_ratio: float = 0.0,
) -> PoseAssessment:
    """Evaluate one COCO-17 pose using body-relative geometry.

    The rule intentionally uses shoulders, elbows and wrists. Checking wrists
    alone accepted poses with both hands barely above shoulder height and made
    the result too sensitive to one noisy keypoint. ROI and minimum-size gates
    are camera-relative, so the same configuration works at different
    resolutions.
    """
    if len(keypoints) <= RIGHT_WRIST:
        return PoseAssessment(False, 0.0)

    required = [
        keypoints[LEFT_SHOULDER],
        keypoints[RIGHT_SHOULDER],
        keypoints[LEFT_ELBOW],
        keypoints[RIGHT_ELBOW],
        keypoints[LEFT_WRIST],
        keypoints[RIGHT_WRIST],
    ]
    if any(len(point) < 2 for point in required):
        return PoseAssessment(False, 0.0)

    confidences = [float(point[2]) if len(point) > 2 else 1.0 for point in required]
    confidence = min(confidences)
    # Arms decide the gesture. Shoulders may be half out of the picture (a
    # player right under the camera or at the edge), so they can be accepted
    # with a lower confidence than elbows and wrists.
    shoulder_floor = min_keypoint_confidence * max(0.0, min(1.0, shoulder_confidence_factor))
    if min(confidences[2:]) < min_keypoint_confidence or min(confidences[:2]) < shoulder_floor:
        return PoseAssessment(False, confidence)

    left_shoulder, right_shoulder, left_elbow, right_elbow, left_wrist, right_wrist = required
    shoulder_span = abs(float(left_shoulder[0]) - float(right_shoulder[0]))
    shoulder_mid_y = (float(left_shoulder[1]) + float(right_shoulder[1])) / 2
    hip_points = [keypoints[index] for index in (LEFT_HIP, RIGHT_HIP) if len(keypoints) > index]
    visible_hips = [point for point in hip_points if len(point) > 2 and float(point[2]) >= min_keypoint_confidence]
    torso_height = abs(shoulder_mid_y - sum(float(point[1]) for point in visible_hips) / len(visible_hips)) if visible_hips else shoulder_span * 1.35
    body_scale = max(shoulder_span, torso_height, 12.0)
    vertical_margin = max(3.0, body_scale * 0.08)
    wrist_spread_ratio = abs(float(left_wrist[0]) - float(right_wrist[0])) / body_scale

    visible = [
        point for point in keypoints
        if len(point) >= 2 and (len(point) < 3 or float(point[2]) >= min_keypoint_confidence)
    ]
    center: tuple[float, float] | None = None
    body_height_ratio = 0.0
    inside_roi = True
    normalized_left_wrist: tuple[float, float] | None = None
    normalized_right_wrist: tuple[float, float] | None = None
    if visible and frame_size:
        frame_width, frame_height = frame_size
        xs = [float(point[0]) for point in visible]
        ys = [float(point[1]) for point in visible]
        center = ((min(xs) + max(xs)) / 2 / max(frame_width, 1), (min(ys) + max(ys)) / 2 / max(frame_height, 1))
        body_height_ratio = (max(ys) - min(ys)) / max(frame_height, 1)
        left, top, right, bottom = roi
        inside_roi = left <= center[0] <= right and top <= center[1] <= bottom
        normalized_left_wrist = (
            float(left_wrist[0]) / max(frame_width, 1),
            float(left_wrist[1]) / max(frame_height, 1),
        )
        normalized_right_wrist = (
            float(right_wrist[0]) / max(frame_width, 1),
            float(right_wrist[1]) / max(frame_height, 1),
        )

    # A smash, a bandeja or a serve keeps one arm pointing at the ball while the
    # racket arm stays cocked at shoulder height. A celebration lifts both arms
    # to a similar height, which separates the two even when a smash is held
    # longer than the gesture needs.
    wrist_lifts = (
        (float(left_shoulder[1]) - float(left_wrist[1])) / body_scale,
        (float(right_shoulder[1]) - float(right_wrist[1])) / body_scale,
    )
    elbow_lifts = (
        (float(left_shoulder[1]) - float(left_elbow[1])) / body_scale,
        (float(right_shoulder[1]) - float(right_elbow[1])) / body_scale,
    )
    arm_asymmetry_ratio = max(abs(wrist_lifts[0] - wrist_lifts[1]), abs(elbow_lifts[0] - elbow_lifts[1]))
    symmetric = max_arm_asymmetry_ratio <= 0 or arm_asymmetry_ratio <= max_arm_asymmetry_ratio

    # Hands resting on the head, fixing the hair or preparing an overhead shot
    # keep the wrists around head height. The gesture stretches the arms: both
    # wrists end up clearly above the head, measured in torso heights.
    high_enough = min_wrist_height_ratio <= 0 or min(wrist_lifts) >= min_wrist_height_ratio

    arms_up = (
        float(left_wrist[1]) < float(left_shoulder[1]) - vertical_margin
        and float(right_wrist[1]) < float(right_shoulder[1]) - vertical_margin
        and float(left_elbow[1]) < float(left_shoulder[1]) - body_scale * min_elbow_lift_ratio
        and float(right_elbow[1]) < float(right_shoulder[1]) - body_scale * min_elbow_lift_ratio
        and symmetric
        and float(left_wrist[1]) < float(left_elbow[1]) - body_scale * 0.05
        and float(right_wrist[1]) < float(right_elbow[1]) - body_scale * 0.05
        and inside_roi
        and body_height_ratio >= min_person_height_ratio
    )
    raised = (
        arms_up
        and high_enough
        # A deliberate Vivoo gesture is a visible V. During smashes both hands
        # can rise briefly, but they normally converge around the racket.
        and wrist_spread_ratio >= min_wrist_spread_ratio
    )
    # Arms wide open. Two ways to qualify, both measured on club matches:
    # bent arms with the wrists very far apart (a celebration with the elbows
    # out), or stretched arms a little less apart. Hands that converge on the
    # racket, as in every overhead shot, never get here.
    lowest_wrist = min(wrist_lifts)
    open_arms = arms_up and (
        (
            open_bent_spread_ratio > 0 and open_bent_height_ratio > 0
            and lowest_wrist >= open_bent_height_ratio and wrist_spread_ratio >= open_bent_spread_ratio
        )
        or (
            open_high_spread_ratio > 0 and min_wrist_height_ratio > 0
            and lowest_wrist >= min_wrist_height_ratio and wrist_spread_ratio >= open_high_spread_ratio
        )
    )
    return PoseAssessment(
        raised,
        confidence,
        center,
        body_height_ratio,
        inside_roi,
        normalized_left_wrist,
        normalized_right_wrist,
        wrist_spread_ratio,
        arm_asymmetry_ratio,
        open_arms,
    )
