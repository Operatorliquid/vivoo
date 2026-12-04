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
