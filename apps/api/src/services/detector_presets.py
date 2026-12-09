"""Gesture-detector settings managed from the cloud.

The capture agent applies the ``detector`` block of its camera configuration,
so sensitivity can be changed from the dashboard or by the platform team
without visiting the club. Values were measured on recorded matches with
``apps/capture-agent/tools/evaluate_gestures.py``.
"""

from __future__ import annotations

from typing import Any


DEFAULT_PRESET = "balanced"

_BALANCED: dict[str, Any] = {
    "pose_image_size": 960,
    # Near players are large: the full-picture pass runs small and the far
    # side keeps the zoomed 960 px pass. Measured: same detections, 40% less
    # time per frame.
    "pose_near_image_size": 480,
    "pose_person_confidence": 0.25,
    "pose_keypoint_confidence": 0.25,
    "pose_shoulder_confidence_factor": 0.5,
    "pose_far_zoom": True,
    "pose_min_person_height_ratio": 0.03,
    "pose_min_wrist_spread_ratio": 0.30,
    "pose_max_arm_asymmetry_ratio": 0.45,
    "pose_min_wrist_height_ratio": 0.55,
    "gesture_min_positive_ratio": 0.75,
    # Half a second at the 12+ fps of the OpenVINO engine is 6-7 frames in a
    # row. Measured on a real test match and a day of club clips: 5/7 and
    # 11/11 real gestures, 0/5 false (a full second caught 2/7).
    "gesture_hold_seconds": 0.5,
    "gesture_release_seconds": 0.75,
    "gesture_min_wrist_lift_ratio": 0.10,
    "gesture_min_local_motion": 0.03,
    "gesture_max_gap_seconds": 0.9,
    "gesture_merge_window_seconds": 5.0,
    # Second rule (app 0.9.17+): arms wide open in a V count after 0.35 s and
    # may be bent (wrists 0.35 torsos above the shoulders and a torso apart),
    # or stretched and 0.8 torsos apart. Measured on the test match, the club
    # clips and an 87-minute match: 6/7 instead of 5/7 at 13 fps and 5/7
    # instead of 4/7 at 11 fps, 11/11 real clips, no false one, no new
    # highlight in the long match. A jump smash holds both arms up about 0.3 s.
    "gesture_open_hold_seconds": 0.35,
    "pose_open_bent_height_ratio": 0.35,
    "pose_open_bent_spread_ratio": 1.0,
    "pose_open_high_spread_ratio": 0.8,
    # Second look (app 0.9.17+): when the live detector doubts (arms that look
    # raised but unclear, typically a far player on the light stream), the
    # last seconds of the full-quality recording on the club PC are examined
    # around that player with these same rules. Measured: a far gesture the
    # light stream lost was confirmed with 0.98 confidence; the 60 doubts of an
    # 87-minute match produced no highlight.
    "gesture_second_look": True,
    # What the second look asks for (app 0.9.19+), never less than the live
    # rules. Its picture is clear enough to see both arms of a smash "open" for
    # 0.35-0.45 s: with the live 0.35 s it made two false highlights in one
    # match (reproduced, confidence 0.93). With 0.7 / 0.5 that smash is
    # rejected and the two real gestures it rescued that day (far and mid
    # court) are kept; with 0.7 / 0.7 the mid-court one is lost.
    "second_look_hold_seconds": 0.7,
    "second_look_open_hold_seconds": 0.5,
    # A new gesture within this many seconds of a highlight is the same celebration
    # and makes no second video (app 0.9.21+); later ones start where the previous ended.
    "gesture_repeat_seconds": 20.0,
    # How hard the detector pushes the club computer (app 0.9.19+). The club PC
    # ran at 95-100% for whole matches while its detector fell from 15 frames a
    # second to 5; the same detector does 25 on two small server threads. A
    # steady 12 on three threads, on the processor (1; 0 = the engine chooses,
    # 2 = integrated graphics).
    "pose_detector_fps": 15,
    "pose_inference_threads": 3,
    "pose_engine": 1,
    # Stream the live detector watches (app 0.9.20+): 1 = the light one when the
    # camera has it, 0 = the main one unless the computer falls behind, 2 = main.
    "pose_stream": 1,
    # The skeleton (no picture) of every doubt and highlight is sent as a
    # training example for the gesture judge.
    "gesture_samples": True,
}

DETECTOR_PRESETS: dict[str, dict[str, Any]] = {
    # Recommended: the values validated on real matches.
    "balanced": _BALANCED,
    # Fewer accidental highlights: a longer, wider and more symmetric gesture.
    "strict": {
        **_BALANCED,
        "pose_person_confidence": 0.30,
        "pose_keypoint_confidence": 0.30,
        "pose_min_wrist_spread_ratio": 0.45,
        "pose_max_arm_asymmetry_ratio": 0.35,
        "pose_min_wrist_height_ratio": 0.65,
        "gesture_hold_seconds": 1.0,
        "gesture_open_hold_seconds": 0.0,   # the plain rule only
        "gesture_second_look": False,
    },
    # Never miss a gesture: shorter hold and lower confidence.
    "sensitive": {
        **_BALANCED,
        "pose_person_confidence": 0.20,
        "pose_keypoint_confidence": 0.20,
        "pose_min_wrist_spread_ratio": 0.20,
        "pose_max_arm_asymmetry_ratio": 0.55,
        "pose_min_wrist_height_ratio": 0.45,
        "gesture_min_positive_ratio": 0.6,
        "gesture_hold_seconds": 0.4,
    },
}

# Settings the platform team may override per camera: (minimum, maximum).
OVERRIDE_RANGES: dict[str, tuple[float, float]] = {
    "pose_image_size": (320, 1600),
    "pose_near_image_size": (0, 1600),
    "pose_person_confidence": (0.05, 0.9),
    "pose_keypoint_confidence": (0.05, 0.9),
    "pose_shoulder_confidence_factor": (0.0, 1.0),
    "pose_min_person_height_ratio": (0.0, 0.5),
    "pose_min_wrist_spread_ratio": (0.0, 2.0),
    "pose_max_arm_asymmetry_ratio": (0.0, 2.0),
    "gesture_hold_seconds": (0.4, 5.0),
    "gesture_release_seconds": (0.2, 5.0),
    "gesture_min_wrist_lift_ratio": (0.0, 1.0),
    "gesture_min_local_motion": (0.0, 1.0),
    "gesture_max_gap_seconds": (0.2, 3.0),
    "pose_min_wrist_height_ratio": (0.0, 1.5),
    "gesture_min_positive_ratio": (0.0, 1.0),
    "gesture_merge_window_seconds": (0.0, 60.0),
    "gesture_open_hold_seconds": (0.0, 5.0),
    "second_look_hold_seconds": (0.0, 5.0),
    "second_look_open_hold_seconds": (0.0, 5.0),
    "gesture_repeat_seconds": (0.0, 120.0),
    "pose_detector_fps": (5, 25),
    "pose_inference_threads": (0, 16),
    "pose_engine": (0, 2),
    "pose_stream": (0, 2),
    "pose_open_bent_height_ratio": (0.1, 1.5),
    "pose_open_bent_spread_ratio": (0.5, 3.0),
    "pose_open_high_spread_ratio": (0.3, 3.0),
}
INTEGER_SETTINGS = {"pose_image_size", "pose_near_image_size", "pose_detector_fps", "pose_inference_threads", "pose_engine", "pose_stream"}
BOOLEAN_SETTINGS = {"pose_far_zoom", "gesture_second_look", "gesture_samples"}


def normalize_preset(value: object) -> str:
    return str(value) if str(value) in DETECTOR_PRESETS else DEFAULT_PRESET


def validate_overrides(overrides: object) -> dict[str, Any]:
    """Return only well-formed overrides; raise ValueError on a bad value."""
    if overrides in (None, ""):
        return {}
    if not isinstance(overrides, dict):
        raise ValueError("Los ajustes del detector deben ser un objeto")
    clean: dict[str, Any] = {}
    for key, value in overrides.items():
        if key in BOOLEAN_SETTINGS:
            if not isinstance(value, bool):
                raise ValueError(f"{key} debe ser verdadero o falso")
            clean[key] = value
            continue
        if key not in OVERRIDE_RANGES:
            raise ValueError(f"Ajuste de detector desconocido: {key}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} debe ser un número")
        minimum, maximum = OVERRIDE_RANGES[key]
        if not minimum <= float(value) <= maximum:
            raise ValueError(f"{key} debe estar entre {minimum} y {maximum}")
        clean[key] = int(value) if key in INTEGER_SETTINGS else float(value)
    return clean


def validate_far_zone(zone: object) -> list[float] | None:
    if zone in (None, "", []):
        return None
    if not isinstance(zone, (list, tuple)) or len(zone) != 4:
        raise ValueError("La zona lejana debe tener cuatro coordenadas")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in zone):
        raise ValueError("La zona lejana debe tener cuatro números")
    left, top, right, bottom = (float(item) for item in zone)
    if not (0.0 <= left < right <= 1.0 and 0.0 <= top < bottom <= 1.0):
        raise ValueError("La zona lejana debe estar dentro de la imagen")
    if right - left < 0.1 or bottom - top < 0.1:
        raise ValueError("La zona lejana es demasiado pequeña")
    return [left, top, right, bottom]


def detector_settings(camera: dict[str, Any]) -> dict[str, Any]:
    """Resolve the settings one camera's agent must apply."""
    settings = dict(DETECTOR_PRESETS[normalize_preset(camera.get("detector_preset"))])
    try:
        settings.update(validate_overrides(camera.get("detector_overrides")))
        settings["pose_far_zone"] = validate_far_zone(camera.get("detector_far_zone"))
    except ValueError:
        settings["pose_far_zone"] = None
    return settings
