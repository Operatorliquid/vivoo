"""The next match starts recording at once; the previous one is finished aside."""
from pathlib import Path
import shutil
import subprocess
import threading
import time
from uuid import UUID

import pytest

from camera.recorder import LocalRecorder
from client.api_client import AgentApiError
from config import AgentConfig, CameraConfig
from runtime.agent import UPLOADED_MARK, LocalAgentRuntime

from test_progressive_upload import FakeApi, _record_segments
from test_session_recording import FakeProcess, _segments, _wait_for

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg no disponible")
FIRST = "00000000-0000-0000-0000-000000000a01"
SECOND = "00000000-0000-0000-0000-000000000a02"


def _runtime(tmp_path: Path, runner=None) -> tuple[LocalAgentRuntime, list[FakeProcess], list[list[str]]]:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    processes: list[FakeProcess] = []
    commands: list[list[str]] = []

    def popen(command, **_kwargs):
        commands.append(command)
        processes.append(FakeProcess())
        return processes[-1]

    runtime.recorder = LocalRecorder(config.resolved_storage_dir, popen=popen, runner=runner or subprocess.run)
    return runtime, processes, commands


def test_the_next_match_records_at_once_while_the_previous_is_still_being_built(tmp_path: Path) -> None:
    building = threading.Event()
    release = threading.Event()
    joined: list[list[str]] = []

    def slow_join(command, **_kwargs):      # joining a whole match takes minutes on the club PC
        building.set()
        release.wait(10)
        joined.append(command)
        Path(command[-1]).write_bytes(b"mp4")

    runtime, processes, _commands = _runtime(tmp_path, runner=slow_join)
    runtime.flush_media_outbox = lambda: False
    runtime.state.update(active_session_id=FIRST)
    runtime.sync_recording()
    for index in range(4):                   # not real video: these cannot go up in chunks
        (runtime.recorder.session_dir / f"segment-{index:06d}.ts").write_bytes(b"ts")

    runtime.state.update(active_session_id=SECOND)      # somebody scans the QR
    started = time.monotonic()
    runtime.sync_recording()
    assert time.monotonic() - started < 2.0             # no waiting for the join
    assert runtime.recorder.running and runtime.recorder.session_id == SECOND
    assert runtime.state.snapshot()["recording_session_id"] == SECOND
    assert processes[0].terminated and len(processes) == 2
    assert building.wait(5) and not joined              # the first match is still being built...
    assert runtime.outbox.pending_media() == []
    # ...and neither the watchdog nor the recovery touch it or the new match meanwhile.
    runtime.sync_recording()
    assert runtime.recover_orphaned_recordings() == 0
    assert len(processes) == 2 and runtime.recorder.session_id == SECOND

    release.set()
    pending = _wait_for(lambda: runtime.outbox.pending_media())
    assert [item["upload_id"] for item in pending] == [f"recording:{FIRST}"]
    assert not runtime._match_dir(FIRST).exists()
    assert runtime.recorder.session_dir.is_dir() and runtime.recorder.running
    assert "BELOW_NORMAL" not in str(joined) and joined[0][0] == "ffmpeg"


@needs_ffmpeg
def test_a_match_ends_by_sending_only_its_last_chunk(tmp_path: Path) -> None:
    runtime, _processes, commands = _runtime(tmp_path)
    runtime.api = FakeApi()
    runtime.state.update(active_session_id=FIRST)
    runtime.sync_recording()
    _record_segments(runtime.recorder.session_dir, 30)
    assert runtime.cut_progressive_chunks() == 2
    runtime.flush_media_outbox()

    order: list[str] = []
    start, cut = runtime.recorder.start, runtime.progressive.cut
    runtime.recorder.start = lambda *args, **kwargs: (order.append("new match recording"), start(*args, **kwargs))[1]
    runtime.progressive.cut = lambda *args, **kwargs: (order.append("last chunk of the old one"), cut(*args, **kwargs))[1]
    runtime.state.update(active_session_id=SECOND)
    started = time.monotonic()
    runtime.sync_recording()
    assert time.monotonic() - started < 3.0
    assert runtime.recorder.session_id == SECOND and runtime.recorder.running
    assert order == ["new match recording", "last chunk of the old one"]
    # Nothing was joined into a whole file, here or in the background.
    assert not (runtime.config.resolved_storage_dir / "recordings" / f"session-{FIRST}.mp4").exists()
    assert not runtime._finishing
    # The segments stay until the server says it has the match...
    assert runtime._match_segments(FIRST)
    _wait_for(lambda: runtime.outbox.pending_media_count() == 0 or (runtime.flush_media_outbox() and False))
    for _ in range(50):
        if runtime.outbox.pending_media_count() == 0:
            break
        runtime.flush_media_outbox()
        time.sleep(0.05)
    assert runtime.api.uploads == [("recording_chunk", 0), ("recording_chunk", 1), ("recording_chunk", 2)]
    assert runtime.api.finalized == [(UUID(FIRST), 3, 0)]
    # ...and then they go.
    assert not runtime._match_dir(FIRST).exists()
    assert runtime._match_dir(SECOND).is_dir()
    # The recorder was only ever started, never asked to build a file.
    assert all("segment" in " ".join(command) for command in commands)


@needs_ffmpeg
def test_a_short_match_also_goes_up_in_chunks(tmp_path: Path) -> None:
    runtime, _processes, _commands = _runtime(tmp_path)
    runtime.api = FakeApi()
    runtime.state.update(active_session_id=FIRST)
    runtime.sync_recording()
    _record_segments(runtime.recorder.session_dir, 5)     # ended before the first minute
    runtime.state.update(active_session_id=None)
    runtime.sync_recording()
    for _ in range(50):
        if runtime.outbox.pending_media_count() == 0 and runtime.api.finalized:
            break
        runtime.flush_media_outbox()
        time.sleep(0.05)
    assert runtime.api.uploads == [("recording_chunk", 0)]
    assert runtime.api.finalized == [(UUID(FIRST), 1, 0)]
    assert not runtime.recorder.running


def test_a_match_on_its_way_up_is_left_alone_and_a_confirmed_one_is_cleaned(tmp_path: Path) -> None:
    runtime, _processes, _commands = _runtime(tmp_path)
    root = runtime.config.resolved_storage_dir
    waiting = _segments(root, FIRST)
    runtime.outbox.enqueue_media(
        upload_id=f"recording_finalize:{FIRST}", session_id=FIRST, media_type="recording_finalize",
        content_type="application/json", local_source_path=runtime.progress_marker(FIRST),
    )
    confirmed = _segments(root, SECOND)
    (confirmed.parent / UPLOADED_MARK).write_text("ok", encoding="utf-8")

    assert runtime.recover_orphaned_recordings() == 0
    assert waiting.is_dir() and len(list(waiting.glob("segment-*.ts"))) == 3   # the safety net stays
    assert not confirmed.parent.exists()
    assert [item["upload_id"] for item in runtime.outbox.pending_media()] == [f"recording_finalize:{FIRST}"]


def test_if_the_server_keeps_missing_chunks_the_whole_match_is_built_from_the_segments(tmp_path: Path) -> None:
    built: list[list[str]] = []

    def join(command, **_kwargs):
        built.append(command)
        Path(command[-1]).write_bytes(b"mp4")

    runtime, _processes, _commands = _runtime(tmp_path, runner=join)
    runtime.api = FakeApi()
    runtime.api.finalize_error = AgentApiError("409: Faltan 1 partes del partido")
    _segments(runtime.config.resolved_storage_dir, FIRST)
    runtime.progressive._save(FIRST, {"next_segment": 3, "next_index": 1, "rotation_degrees": 90})
    assert runtime._finish_match(FIRST, 90) == "queued"

    for _ in range(runtime.FINALIZE_ATTEMPTS_BEFORE_WHOLE_UPLOAD):
        runtime.flush_media_outbox()
    _wait_for(lambda: ("recording", None) in runtime.api.uploads)
    assert ("recording", None) in runtime.api.uploads
    assert "-display_rotation:v:0" in built[0] and "90" in built[0]     # the rotation is kept
    assert _wait_for(lambda: runtime.outbox.pending_media_count() == 0)
    assert not runtime._match_dir(FIRST).exists()


def test_the_computer_keeps_reporting_while_the_main_cycle_is_busy(tmp_path: Path) -> None:
    runtime, _processes, _commands = _runtime(tmp_path)
    beats: list[str] = []

    class Api:
        def heartbeat(self, _camera, status, *_args, **_kwargs):
            beats.append(status)

    runtime.api = Api()
    assert runtime.keep_heartbeat() is False           # nothing was ever reported: nothing to repeat
    runtime._heartbeat("online")                       # the main cycle reports...
    assert beats == ["online"]
    assert runtime.keep_heartbeat() is False           # ...and is on time
    runtime._last_heartbeat_try -= 60                  # then it gets stuck for a minute
    assert runtime.keep_heartbeat() is True
    assert beats == ["online", "online"]
    assert runtime.keep_heartbeat() is False           # once, not in a loop
