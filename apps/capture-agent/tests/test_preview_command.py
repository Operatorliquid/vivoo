"""The panel's still picture must not cost a 4K decode."""
from camera import preview


def _command(monkeypatch, fps: int, light: bool = False) -> list[str]:
    seen: list[list[str]] = []

    class Done:
        stdout = None

        def poll(self):
            return 0

    monkeypatch.setattr(preview.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(preview, "_start_preview", lambda command: seen.append(command) or Done())
    list(preview.stream_mjpeg("rtsp://camera/stream1", fps, light=light))
    return seen[0]


def test_the_still_picture_decodes_key_pictures_only(monkeypatch) -> None:
    command = _command(monkeypatch, 1)
    assert command[command.index("-skip_frame") + 1] == "nokey"
    assert command.index("-skip_frame") < command.index("-i")          # an input option: it tells the decoder
    assert "fps=1," in command[command.index("-vf") + 1]


def test_the_moving_picture_keeps_every_frame(monkeypatch) -> None:
    assert "-skip_frame" not in _command(monkeypatch, 15)
