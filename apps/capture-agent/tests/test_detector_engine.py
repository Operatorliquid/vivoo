"""The helper library must not keep a thread per core spinning between frames."""
from __future__ import annotations

import sys
from types import SimpleNamespace

from inference.yolo_pose import YoloPoseDetector


def fake_torch(threads: list[int]) -> SimpleNamespace:
    return SimpleNamespace(set_num_threads=lambda count: threads.append(count), get_num_threads=lambda: threads[-1])


def test_one_helper_thread_once_the_accelerated_engine_is_loaded(monkeypatch) -> None:
    threads = [7]                                   # what the library takes on an eight-thread computer
    monkeypatch.setitem(sys.modules, "torch", fake_torch(threads))
    detector = YoloPoseDetector()
    detector._calm_helper_threads()
    assert threads[-1] == 1 and detector.helper_threads == 1


def test_helper_threads_can_be_left_alone(monkeypatch) -> None:
    threads = [7]
    monkeypatch.setitem(sys.modules, "torch", fake_torch(threads))
    detector = YoloPoseDetector(torch_threads=0)
    detector._calm_helper_threads()
    assert threads == [7] and detector.helper_threads == 7


def test_idle_threads_are_told_to_sleep_before_the_library_loads() -> None:
    import os

    import main  # noqa: F401  (setting it is a side effect of loading the program)

    assert os.environ.get("KMP_BLOCKTIME") == "0"


def test_the_live_detector_keeps_the_model_while_second_looks_queue() -> None:
    """Queued second looks took the model for 20-30 s at a time and the live detector fell from 10 FPS to 2-3."""
    import threading
    import time

    detector = YoloPoseDetector()
    order: list[str] = []

    def work(tag: str):
        def run(*_args, **_kwargs):
            order.append(tag)
            time.sleep(0.004)
            return []
        return run

    detector._detect = work("live")          # type: ignore[method-assign]
    detector._predict = work("look")         # type: ignore[method-assign]
    stop = threading.Event()

    def looks() -> None:
        while not stop.is_set():
            detector.predict_background(None, None, 640)

    def live() -> None:
        while not stop.is_set():
            detector.detect(None, None)

    threads = [threading.Thread(target=looks), threading.Thread(target=live)]
    for thread in threads:
        thread.start()
    time.sleep(0.6)
    stop.set()
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads)
    lives, seen = order.count("live"), order.count("look")
    assert seen >= 10                         # the second look still advances...
    assert lives >= 1.5 * seen                # ...but the live detector gets most of the model


def test_a_second_look_runs_freely_when_no_match_is_being_watched() -> None:
    detector = YoloPoseDetector()
    calls: list[int] = []
    detector._predict = lambda model, image, x, y, size: calls.append(size) or []      # type: ignore[method-assign]
    for _ in range(5):
        detector.predict_background(None, None, 720)
    assert calls == [720] * 5
