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


def _looking_runtime(tmp_path: Path, monkeypatch, verdicts: dict[float, float | None]):
    """A runtime whose match ends with doubts still waiting for their second look."""
    import os
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import runtime.agent as agent_module
    from inference.second_look import Doubt

    def runner(command, **_kwargs):
        if command[0] == "ffprobe":
            return SimpleNamespace(stdout="60.0\n")
        Path(command[-1]).write_bytes(b"mp4")
        return SimpleNamespace(stdout="")

    runtime, _processes, _commands = _runtime(tmp_path, runner=runner)
    runtime.flush_media_outbox = lambda: False
    runtime.flush_outbox = lambda: None
    runtime.state.update(active_session_id=FIRST)
    runtime.sync_recording()
    now = time.time()
    for index in range(12):                                  # the last minute of the match, in 5 s segments
        segment = runtime.recorder.session_dir / f"segment-{index:06d}.ts"
        segment.write_bytes(b"ts")
        os.utime(segment, (now - 60 + 5 * (index + 1), now - 60 + 5 * (index + 1)))
    seen: list[dict] = []

    class FakeLook:
        def __init__(self, detector, segments, new_rules, on_confirmed, segment_seconds=5.0, camera_fps=None, finished=False):
            self.segments, self.finished, self.on_sample = segments, finished, None

        def examine(self, doubt):
            seen.append({
                "ago": round(now - doubt.at), "finished": self.finished, "segments": len(self.segments()),
                "recording_next": runtime.recorder.session_id, "kept": FIRST in runtime._looking,
            })
            return verdicts[round(now - doubt.at)]

    monkeypatch.setattr(agent_module, "SecondLook", FakeLook)
    main = SimpleNamespace(examined=0, confirmed=0, camera_fps=lambda: 25.0, on_sample=None)
    waiting = [Doubt((0.4, 0.2), 0.12, now - ago) for ago in sorted(verdicts, reverse=True)]
    runtime.gesture_monitor = SimpleNamespace(
        detector=object(), fresh_rules=lambda: None, second_look=main, running=False, source=None,
        take_pending_looks=lambda: [waiting.pop(0) for _ in range(len(waiting))],
        confirm=lambda confidence, at: runtime._handle_gesture(confidence, datetime.fromtimestamp(at, timezone.utc)),
        start=lambda *_a, **_k: None, stop=lambda: None,
    )
    return runtime, seen, main, now


def test_doubts_waiting_when_a_match_ends_are_looked_at_on_its_own_recording(tmp_path: Path, monkeypatch) -> None:
    """They used to be thrown away: a gesture after the last point of a match never became a highlight."""
    runtime, seen, main, now = _looking_runtime(tmp_path, monkeypatch, {40: None, 12: 0.93})
    runtime.state.update(active_session_id=SECOND)          # the next players scan the QR
    started = time.monotonic()
    runtime.sync_recording()
    assert time.monotonic() - started < 2.0 and runtime.recorder.session_id == SECOND      # nobody waits for the looks

    assert _wait_for(lambda: FIRST not in runtime._looking)
    events = runtime.outbox.pending()                       # the match lets go only once its highlight is cut
    # Both doubts were examined on the finished match, while the next one was already recording.
    assert [look["ago"] for look in seen] == [40, 12]
    assert all(look["finished"] and look["segments"] == 12 and look["recording_next"] == SECOND and look["kept"] for look in seen)
    assert (main.examined, main.confirmed) == (2, 1)
    # The confirmed one is a highlight of the match that ended, not of the one being played.
    assert len(events) == 1
    payload = events[0]["payload"] if "payload" in events[0] else events[0]
    payload = __import__("json").loads(payload) if isinstance(payload, str) else payload
    assert payload["session_id"] == FIRST
    assert abs(__import__("datetime").datetime.fromisoformat(payload["occurred_at"]).timestamp() - (now - 12)) < 0.5
    assert Path(payload["local_source_path"]).exists()


def test_a_finished_match_keeps_its_segments_until_its_late_highlight_is_cut(tmp_path: Path, monkeypatch) -> None:
    """The look confirmed a gesture and let go of the match at once; the highlight, cut by
    its own thread, then found the recording gone (15 Dec 2026, on a loaded test runner)."""
    from runtime.agent import UPLOADED_MARK

    runtime, _seen, _main, _now = _looking_runtime(tmp_path, monkeypatch, {12: 0.93})
    cutting, release = threading.Event(), threading.Event()
    cut = runtime._process_late_gesture
    at_cut: dict[str, object] = {}

    def slow_cut(event, match):
        cutting.set()
        release.wait(5.0)                                    # a busy computer: the cut starts late
        at_cut.update(held=FIRST in runtime._looking, segments=len(runtime._match_segments(FIRST)))
        cut(event, match)

    runtime._process_late_gesture = slow_cut
    runtime.state.update(active_session_id=SECOND)
    runtime.sync_recording()
    assert cutting.wait(5.0)
    # The server confirms it has the whole match while the highlight is still to be cut.
    runtime._match_reached_the_server(FIRST)
    time.sleep(0.15)
    assert FIRST in runtime._looking and len(runtime._match_segments(FIRST)) == 12
    assert (runtime._match_dir(FIRST) / UPLOADED_MARK).exists()
    release.set()

    events = _wait_for(lambda: runtime.outbox.pending())
    assert at_cut == {"held": True, "segments": 12} and len(events) == 1
    # Only then the match lets go of its recording.
    assert _wait_for(lambda: FIRST not in runtime._looking)
    assert _wait_for(lambda: not runtime._match_dir(FIRST).exists())
    assert runtime._late_clips == {}


def test_a_finished_match_keeps_its_segments_until_its_last_looks_are_done(tmp_path: Path, monkeypatch) -> None:
    release = threading.Event()
    runtime, seen, _main, _now = _looking_runtime(tmp_path, monkeypatch, {20: None})
    import runtime.agent as agent_module

    slow = agent_module.SecondLook

    class SlowLook(slow):
        def examine(self, doubt):
            release.wait(5)
            return super().examine(doubt)

    monkeypatch.setattr(agent_module, "SecondLook", SlowLook)
    runtime.state.update(active_session_id=None)             # the match ends and nobody else plays
    runtime.sync_recording()
    assert FIRST in runtime._looking
    # The server already has the whole match: the segments would be removed now...
    runtime._match_reached_the_server(FIRST)
    assert runtime._match_segments(FIRST), "the second look still needs them"
    assert runtime.recover_orphaned_recordings() == 0 and runtime._match_segments(FIRST)
    release.set()
    assert _wait_for(lambda: FIRST not in runtime._looking)
    assert _wait_for(lambda: not runtime._match_dir(FIRST).exists())     # ...and are removed once it is done
    assert seen and seen[0]["segments"] == 12


def test_a_point_played_right_after_another_starts_where_the_first_video_ended(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    runtime, _processes, _commands = _runtime(tmp_path)
    first = datetime(2026, 12, 9, 18, 0, 0, tzinfo=timezone.utc)
    assert runtime._seconds_before(FIRST, first) == 30                               # 30 s before, 8 after
    assert runtime._seconds_before(FIRST, first + timedelta(seconds=25)) == 17       # starts where the first ended
    assert runtime._seconds_before(FIRST, first + timedelta(seconds=25 + 60)) == 30  # far enough: a full one
    # A gesture confirmed out of order (older than the latest video) keeps its 30 s...
    assert runtime._seconds_before(FIRST, first - timedelta(seconds=50)) == 30
    # ...another match starts from scratch, and a video is never shorter than 5 s before the gesture.
    assert runtime._seconds_before(SECOND, first + timedelta(seconds=26)) == 30
    assert runtime._seconds_before(SECOND, first + timedelta(seconds=26 + 9)) == 5
