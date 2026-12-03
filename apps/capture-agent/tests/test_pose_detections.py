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


def test_accelerated_model_is_used_only_when_it_works(tmp_path, monkeypatch) -> None:
    import sys
    import types

    import pytest

    pytest.importorskip("numpy")
    from inference.yolo_pose import YoloPoseDetector, openvino_model_dir

    model = tmp_path / "pose.pt"
    model.write_bytes(b"pt")
    assert openvino_model_dir(str(model)) is None
    folder = tmp_path / "pose_openvino_model"
    folder.mkdir()
    (folder / "pose.xml").write_text("<net/>")
    assert openvino_model_dir(str(model)) == folder

    loaded: list[str] = []

    class FakeYolo:
        broken = False

        def __init__(self, name, task=None):
            self.name = str(name)
            loaded.append(self.name)

        def predict(self, **_kwargs):
            if FakeYolo.broken and self.name.endswith("_openvino_model"):
                raise RuntimeError("processor not supported")
            return []

    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=FakeYolo))
    monkeypatch.delenv("VIVOO_POSE_ENGINE", raising=False)

    detector = YoloPoseDetector(model_name=str(model))
    detector._load_model()
    assert detector.engine == "openvino"

    FakeYolo.broken = True
    fallback = YoloPoseDetector(model_name=str(model))
    fallback._load_model()
    assert fallback.engine == "torch"
    assert "processor not supported" in fallback.engine_error
    assert loaded[-1] == str(model)

    monkeypatch.setenv("VIVOO_POSE_ENGINE", "torch")
    forced = YoloPoseDetector(model_name=str(model))
    forced._load_model()
    assert forced.engine == "torch" and forced.engine_error is None


def test_motion_baseline_exists_at_any_frame_rate() -> None:
    from collections import deque

    from inference.yolo_pose import reference_for, remember_frame

    for fps in (2, 5, 12, 15, 30):
        history: deque = deque()
        found = 0
        for index in range(fps * 6):
            now = index / fps
            if now >= 1.5 and reference_for(history, now) is not None:
                found += 1
            remember_frame(history, now, index)
            assert len(history) <= 11
        assert found == fps * 6 - int(1.5 * fps + 0.999), fps
