import io
import threading

import pytest

pytest.importorskip("numpy")  # the detector's frame reader needs the vision extra

import camera.frames as frames  # noqa: E402


class FakeProcess:
    def __init__(self, command, payload: bytes):
        self.command = command
        self.stdout = io.BytesIO(payload)
        self.returncode = None

    def poll(self):
        return 1

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 1


def run(monkeypatch, payload: bytes) -> tuple[list[list[str]], int]:
    commands: list[list[str]] = []

    def popen(command, **_kwargs):
        commands.append(command)
        return FakeProcess(command, payload)

    monkeypatch.setattr(frames.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(frames.subprocess, "Popen", popen)
    count = sum(1 for _ in frames.stream_bgr_frames("rtsp://relay/court", threading.Event(), width=2, height=2))
    return commands, count


def test_live_cameras_try_hardware_decoding_and_fall_back_when_it_fails(monkeypatch) -> None:
    monkeypatch.setitem(frames._HARDWARE_DECODING, "enabled", True)
    commands, count = run(monkeypatch, b"")
    assert count == 0
    assert commands[0][commands[0].index("-hwaccel") + 1] == "auto"
    assert frames.hardware_decoding_enabled() is False

    commands, count = run(monkeypatch, bytes(12) * 3)
    assert "-hwaccel" not in commands[0]
    assert count >= 1


def test_working_hardware_decoding_stays_enabled(monkeypatch) -> None:
    monkeypatch.setitem(frames._HARDWARE_DECODING, "enabled", True)
    _commands, count = run(monkeypatch, bytes(12) * 2)
    assert count >= 1
    assert frames.hardware_decoding_enabled() is True


def test_files_never_use_hardware_decoding(monkeypatch) -> None:
    monkeypatch.setitem(frames._HARDWARE_DECODING, "enabled", True)
    commands: list[list[str]] = []
    monkeypatch.setattr(frames.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(frames.subprocess, "Popen", lambda command, **_k: commands.append(command) or FakeProcess(command, b""))
    list(frames.stream_bgr_frames("match.mp4", threading.Event(), width=2, height=2))
    assert "-hwaccel" not in commands[0]
    assert frames.hardware_decoding_enabled() is True
