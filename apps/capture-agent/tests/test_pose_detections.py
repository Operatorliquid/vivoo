from collections import deque
import threading
import time

from camera.frames import _drain_frames, _LatestFrame
from inference.yolo_pose import RawPerson, far_band, merge_detections, reference_for


def raw(box: tuple[float, float, float, float], score: float = 0.9) -> RawPerson:
    return RawPerson([[box[0], box[1], 0.9]] * 17, box, score)


def test_far_band_defaults_to_the_top_centre_of_the_calibrated_zone() -> None:
    assert far_band((0.0, 0.0, 1.0, 1.0), None, 1920, 1080) == (345, 0, 1574, 432)
    assert far_band((0.1, 0.2, 0.9, 1.0), None, 1000, 1000) == (244, 200, 756, 520)
    assert far_band((0.0, 0.0, 1.0, 1.0), (0.19, 0.0, 0.81, 0.38), 1920, 1080) == (364, 0, 1555, 410)
    assert far_band((0.0, 0.0, 1.0, 1.0), (0.5, 0.5, 0.51, 0.51), 1920, 1080) is None


def test_merge_prefers_the_zoomed_detection_inside_the_far_band() -> None:
    band = (300, 0, 1600, 400)
    coarse = raw((900, 100, 940, 200), 0.6)
    detailed = raw((902, 98, 942, 204), 0.5)
    near = raw((400, 600, 600, 1000), 0.9)
    merged = merge_detections([coarse, near], [detailed], band)
    assert merged == [detailed, near] or merged == [near, detailed]


def test_merge_keeps_the_full_body_when_the_band_cuts_a_player() -> None:
    band = (300, 0, 1600, 400)
    whole = raw((900, 250, 980, 520), 0.8)
    cut = raw((900, 250, 980, 400), 0.9)
    assert merge_detections([whole], [cut], band) == [whole]


def test_merge_collapses_duplicates_of_one_person_and_keeps_neighbours() -> None:
    first = raw((100, 100, 200, 400), 0.9)
    ghost = raw((104, 96, 204, 396), 0.3)
    partner = raw((230, 100, 330, 400), 0.8)
    assert merge_detections([first, ghost, partner], [], None) == [first, partner]


def test_motion_reference_is_about_one_second_old_at_any_frame_rate() -> None:
    history = deque([(0.0, "a"), (0.5, "b"), (1.0, "c"), (1.8, "d")])
    assert reference_for(history, 2.0) == "c"
    assert reference_for(deque([(1.5, "x")]), 2.0) is None


def test_live_reader_hands_over_the_newest_frame_and_drops_the_backlog() -> None:
    frames = iter(range(1, 6))
    latest = _LatestFrame()
    stop = threading.Event()
    reader = threading.Thread(target=_drain_frames, args=(lambda: next(frames, None), latest, stop))
    reader.start()
    reader.join(timeout=2)
    assert latest.take(timeout=0.1) == 5
    assert latest.dropped == 4
    assert latest.finished is True
    started = time.monotonic()
    assert latest.take(timeout=0.5) is None
    assert time.monotonic() - started < 0.4
