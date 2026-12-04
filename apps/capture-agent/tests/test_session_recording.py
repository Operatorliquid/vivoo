from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from camera.recorder import LocalRecorder
from config import AgentConfig, CameraConfig
from runtime.agent import LocalAgentRuntime


class FakeProcess:
    def __init__(self) -> None:
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


def test_segmented_recorder_uses_bounded_ring_when_full_match_is_disabled(tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def popen(command, **_kwargs):
        commands.append(command)
        return FakeProcess()

    recorder = LocalRecorder(tmp_path, popen=popen)
    recorder.start("rtsp://relay/court", "session-1", preserve_full_recording=False)

    assert recorder.running
    assert "-segment_time" in commands[0]
    assert commands[0][commands[0].index("-segment_wrap") + 1] == "12"
    assert commands[0][-1].endswith("segment-%06d.ts")
    assert recorder.stop() is None


def test_segmented_recorder_finalizes_full_match_when_enabled(tmp_path: Path) -> None:
    process = FakeProcess()

    def popen(_command, **_kwargs):
        return process

    commands: list[list[str]] = []

    def runner(command, **_kwargs):
        commands.append(command)

    recorder = LocalRecorder(tmp_path, popen=popen, runner=runner)
    recorder.start("rtsp://relay/court", "session-2", preserve_full_recording=True, rotation_degrees=180)
    assert "-segment_wrap" not in recorder.command

    session_dir = tmp_path / "recordings" / "session-session-2" / "segments"
    (session_dir / "segment-000000.ts").write_bytes(b"segment")
    output = recorder.stop()

    assert output == tmp_path / "recordings" / "session-session-2.mp4"
    assert "-display_rotation:v:0" in commands[0]
    assert commands[0][commands[0].index("-display_rotation:v:0") + 1] == "180"


def test_highlight_uses_timestamp_safe_concat_before_trimming(tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def runner(command, **_kwargs):
        commands.append(command)
        if command[0] == "ffprobe":
            return SimpleNamespace(stdout="35.0")
        Path(command[-1]).write_bytes(b"video")
        return SimpleNamespace(stdout="")

    recorder = LocalRecorder(tmp_path, runner=runner)
    recorder.session_dir = tmp_path / "recordings" / "session-test" / "segments"
    recorder.session_dir.mkdir(parents=True)
    for index in range(8):
        (recorder.session_dir / f"segment-{index:06d}.ts").write_bytes(b"segment")

    output = recorder.export_recent_clip(tmp_path / "highlight.mp4", seconds=30)

    assert output.read_bytes() == b"video"
    assert commands[0][commands[0].index("-f") + 1] == "concat"
    assert commands[-1][commands[-1].index("-ss") + 1] == "5.000"


def test_runtime_starts_and_stops_recorder_from_cloud_session(tmp_path: Path) -> None:
    config = AgentConfig(
        storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="camera.local", recording_enabled=False),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)

    calls: list[tuple[str, object]] = []

    class Recorder:
        running = False

        def start(self, _url, session_id, preserve_full_recording, rotation_degrees=0):
            calls.append(("start", session_id, preserve_full_recording, rotation_degrees))
            self.running = True

        def stop(self):
            calls.append(("stop", None))
            self.running = False
            return None

    runtime.recorder = Recorder()

    runtime.state.update(active_session_id="00000000-0000-0000-0000-000000000001")
    runtime.sync_recording()
    assert calls[0] == ("start", "00000000-0000-0000-0000-000000000001", True, 0)

    runtime.state.update(active_session_id=None)
    runtime.sync_recording()
    assert calls[-1] == ("stop", None)


def test_runtime_restarts_a_stalled_recorder_without_ending_the_match(tmp_path: Path) -> None:
    config = AgentConfig(
        relay_rtsp_url="rtsp://127.0.0.1:8554/tveo-camera",
        storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="camera.local"),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)

    class Recorder:
        running = True
        healthy = False

        def restart(self, source):
            assert source == config.relay_rtsp_url
            self.healthy = True

    runtime.recorder = Recorder()
    session_id = "00000000-0000-0000-0000-000000000001"
    runtime.state.update(active_session_id=session_id, recording_session_id=session_id)

    runtime.sync_recording()

    assert runtime.recorder.healthy is True
    assert runtime.state.snapshot()["recording"] is True


def test_gesture_clip_processing_never_blocks_detector_thread(tmp_path: Path) -> None:
    config = AgentConfig(
        storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="camera.local", detection_mode="arms_up"),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    runtime.state.update(active_session_id="00000000-0000-0000-0000-000000000001")
    processing_started = threading.Event()
    allow_finish = threading.Event()

    def slow_clip(_event, **_kwargs):
        processing_started.set()
        allow_finish.wait(timeout=2)

    runtime.highlight_after_seconds = 0
    runtime._queue_event_with_media = slow_clip
    runtime.flush_outbox = lambda: None
    started_at = time.monotonic()

    runtime._handle_gesture(0.95, datetime.now(timezone.utc))

    assert time.monotonic() - started_at < 0.1
    assert processing_started.wait(timeout=1)
    allow_finish.set()


def _segments(root: Path, session_id: str, count: int = 3) -> Path:
    segments = root / "recordings" / f"session-{session_id}" / "segments"
    segments.mkdir(parents=True)
    for index in range(count):
        (segments / f"segment-{index:06d}.ts").write_bytes(b"ts-data")
    return segments


def _wait_for(read, seconds: float = 5.0):
    """Value of ``read()`` once it is truthy (background work finishing)."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = read()
        if value:
            return value
        time.sleep(0.02)
    return read()


def _assembling_runner(commands):
    def runner(command, **_kwargs):
        commands.append(command)
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"mp4")
    return runner


def test_match_is_uploaded_even_if_the_recorder_died_before_it_ended(tmp_path: Path) -> None:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    process = FakeProcess()
    commands: list[list[str]] = []
    runtime.recorder = LocalRecorder(config.resolved_storage_dir, popen=lambda *_a, **_k: process, runner=_assembling_runner(commands))
    session_id = "00000000-0000-0000-0000-0000000000aa"
    runtime.state.update(active_session_id=session_id)
    runtime.sync_recording()
    _ = runtime.recorder.session_dir
    for index in range(3):
        (runtime.recorder.session_dir / f"segment-{index:06d}.ts").write_bytes(b"ts")
    process.returncode = 1  # FFmpeg died mid-match and could not come back
    runtime.recorder.popen = lambda *_a, **_k: SimpleNamespace(poll=lambda: 1, returncode=1)

    runtime.flush_media_outbox = lambda: False
    runtime.state.update(active_session_id=None)  # the match ends
    runtime.sync_recording()

    # These segments cannot go up in chunks, so the whole file is built in the background.
    pending = _wait_for(lambda: runtime.outbox.pending_media())
    assert [item["upload_id"] for item in pending] == [f"recording:{session_id}"]
    assert Path(str(pending[0]["local_source_path"])).name == f"session-{session_id}.mp4"


def test_matches_left_on_disk_are_recovered_after_a_restart(tmp_path: Path) -> None:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    lost = "00000000-0000-0000-0000-0000000000bb"
    active = "00000000-0000-0000-0000-0000000000cc"
    _segments(config.resolved_storage_dir, lost)
    _segments(config.resolved_storage_dir, active)
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    commands: list[list[str]] = []
    runtime.recorder = LocalRecorder(config.resolved_storage_dir, runner=_assembling_runner(commands))
    runtime.flush_media_outbox = lambda: False
    runtime.state.update(active_session_id=active)

    assert runtime.recover_orphaned_recordings() == 1
    pending = _wait_for(lambda: runtime.outbox.pending_media())
    assert [item["upload_id"] for item in pending] == [f"recording:{lost}"]
    # The open match keeps its segments: the recorder continues it.
    assert (config.resolved_storage_dir / "recordings" / f"session-{active}" / "segments").is_dir()
    assert not (config.resolved_storage_dir / "recordings" / f"session-{lost}").exists()
    # Running it again never duplicates the upload.
    assert runtime.recover_orphaned_recordings() == 0


def test_recorder_moves_to_a_direct_camera_connection_when_the_relay_keeps_failing(tmp_path: Path) -> None:
    config = AgentConfig(
        relay_rtsp_url="rtsp://127.0.0.1:8554/tveo-camera",
        storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="10.0.0.9", username="vivoo", password="secret"),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    sources: list[str] = []

    class Recorder:
        running = False
        session_id = None
        rotation_degrees = 0

        def start(self, url, session_id, preserve_full_recording, rotation_degrees=0):
            sources.append(url)
            self.session_id = session_id  # FFmpeg exits right away (camera refused)

        def last_error(self):
            return "Connection refused"

    runtime.recorder = Recorder()
    runtime.state.update(active_session_id="00000000-0000-0000-0000-0000000000dd")
    for _ in range(4):
        runtime.sync_recording()

    assert sources[0] == config.relay_rtsp_url
    assert sources[-1].startswith("rtsp://vivoo:secret@10.0.0.9")
    assert runtime.state.snapshot()["recording_source"] == "direct"


def test_a_clip_ends_at_the_asked_moment_not_at_the_latest_recording(tmp_path: Path) -> None:
    """A gesture confirmed 20 s late still gets the seconds around the gesture."""
    commands: list[list[str]] = []

    def runner(command, **_kwargs):
        commands.append(command)
        if command[0] == "ffprobe":
            return SimpleNamespace(stdout="50.0")
        Path(command[-1]).write_bytes(b"video")
        return SimpleNamespace(stdout="")

    recorder = LocalRecorder(tmp_path, runner=runner)
    recorder.session_dir = tmp_path / "recordings" / "session-test" / "segments"
    recorder.session_dir.mkdir(parents=True)
    now = 1_800_000_000.0
    for index in range(30):                      # 5-second segments; the last one ended "now"
        path = recorder.session_dir / f"segment-{index:06d}.ts"
        path.write_bytes(b"segment")
        ended = now - 5 * (29 - index)
        os.utime(path, (ended, ended))
    joined: list[list[str]] = []
    assemble = recorder._assemble
    recorder._assemble = lambda segments, output, **kw: (joined.append([p.name for p in segments]), assemble(segments, output, **kw))[1]

    recorder.export_recent_clip(tmp_path / "late.mp4", seconds=38, end_at=now - 22)

    # the segment holding that moment ended 20 s ago (2 s after it): it is the last one used,
    # and the cut stops those 2 s short of its end -> 50 - 2 - 38 = 10 s into the joined file
    assert joined[-1][-1] == "segment-000025.ts" and len(joined[-1]) == 10
    assert commands[-1][commands[-1].index("-ss") + 1] == "10.000"

    # with no moment given it is still simply the most recent seconds
    recorder.export_recent_clip(tmp_path / "recent.mp4", seconds=38)
    assert joined[-1][-1] == "segment-000029.ts"
    assert commands[-1][commands[-1].index("-ss") + 1] == "12.000"
