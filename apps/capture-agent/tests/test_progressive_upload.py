from pathlib import Path
import shutil
import subprocess
import time
from uuid import UUID

import pytest

from client.api_client import AgentApiError
from config import AgentConfig, CameraConfig
from runtime.agent import LocalAgentRuntime
from runtime.progressive import ProgressiveRecording

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg no disponible")


def _record_segments(directory: Path, seconds: int) -> list[Path]:
    """One-second MPEG-TS segments cut like the recorder does (video copied)."""
    directory.mkdir(parents=True, exist_ok=True)
    source = directory.parent / "camera.ts"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", str(seconds), "-c:v", "libx264", "-g", "10", "-bf", "0", "-c:a", "aac", "-f", "mpegts", str(source),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac",
        "-f", "segment", "-segment_time", "1", "-reset_timestamps", "1", "-segment_format", "mpegts",
        str(directory / "segment-%06d.ts"),
    ], check=True)
    source.unlink()
    return sorted(directory.glob("segment-*.ts"))


def _duration(path: Path) -> float:
    return float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)


@needs_ffmpeg
def test_chunks_rebuild_the_whole_match_without_losing_seconds(tmp_path: Path) -> None:
    segments = _record_segments(tmp_path / "segments", 30)
    progressive = ProgressiveRecording(tmp_path)

    during = progressive.cut("s1", segments, final=False)
    # The newest segment is still being written and is left for later.
    assert [index for index, _ in during] == [0, 1]
    assert progressive.cut("s1", segments, final=False) == []
    last = progressive.cut("s1", segments, final=True)
    assert [index for index, _ in last] == [2]
    assert progressive.active("s1")

    chunks = [path for _, path in during + last]
    listing = tmp_path / "chunks.txt"
    listing.write_text("".join(f"file '{path}'\n" for path in chunks))
    joined = tmp_path / "match.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
        "-i", str(listing), "-map", "0:v:0", "-map", "0:a?", "-c", "copy", str(joined),
    ], check=True)
    assert abs(_duration(joined) - 30) < 0.6


def test_progress_survives_a_restart_and_a_broken_chunk_falls_back_to_whole_upload(tmp_path: Path) -> None:
    segments = tmp_path / "segments"
    segments.mkdir()
    files = []
    for index in range(30):
        path = segments / f"segment-{index:06d}.ts"
        path.write_bytes(b"ts")
        files.append(path)

    def runner(command, **_kwargs):
        Path(command[-1]).write_bytes(b"chunk")

    ProgressiveRecording(tmp_path, runner=runner).cut("s1", files, final=False)
    restarted = ProgressiveRecording(tmp_path, runner=runner)
    assert restarted.progress("s1")["next_segment"] == 24
    assert [index for index, _ in restarted.cut("s1", files, final=True)] == [2]

    def broken(command, **_kwargs):
        raise subprocess.CalledProcessError(1, command)

    other = ProgressiveRecording(tmp_path, runner=broken)
    assert other.cut("s2", files, final=True) == []
    assert not other.active("s2")


class FakeApi:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, int | None]] = []
        self.finalized: list[tuple[UUID, int, int]] = []
        self.finalize_error: AgentApiError | None = None

    def upload_resumable(self, session_id, media_type, content_type, source_path, part_index=None):
        self.uploads.append((media_type, part_index))
        return {"storage_key": f"sessions/{session_id}/{media_type}/{len(self.uploads)}"}

    def finalize_progressive_recording(self, session_id, chunk_count, rotation_degrees=0):
        if self.finalize_error:
            raise self.finalize_error
        self.finalized.append((session_id, chunk_count, rotation_degrees))
        return {}


@needs_ffmpeg
def test_match_goes_up_in_chunks_while_played_and_finishes_with_the_last_one(tmp_path: Path) -> None:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    runtime.api = FakeApi()
    session_id = "00000000-0000-0000-0000-0000000000dd"
    recorder = runtime.recorder
    recorder.session_id = session_id
    recorder.session_dir = config.resolved_storage_dir / "recordings" / f"session-{session_id}" / "segments"
    recorder.preserve_full_recording = True
    recorder.rotation_degrees = 90
    _record_segments(recorder.session_dir, 30)

    class Running:
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

    recorder.process = Running()
    runtime.state.update(active_session_id=session_id, recording_session_id=session_id)

    assert runtime.cut_progressive_chunks() == 2
    runtime.flush_media_outbox()
    assert runtime.api.uploads == [("recording_chunk", 0), ("recording_chunk", 1)]

    runtime.state.update(active_session_id=None)
    runtime.sync_recording()
    for _ in range(50):  # the end of the match is sent by a background thread
        if runtime.outbox.pending_media_count() == 0:
            break
        time.sleep(0.1)
        runtime.flush_media_outbox()

    assert runtime.api.uploads[-1] == ("recording_chunk", 2)
    assert runtime.api.finalized == [(UUID(session_id), 3, 90)]
    assert ("recording", None) not in runtime.api.uploads
    assert runtime.outbox.pending_media_count() == 0
    # The PC never joined the match: the server does, from the chunks. Once the
    # server confirmed it, nothing of the match is left on the disk.
    assert not (config.resolved_storage_dir / "recordings" / f"session-{session_id}.mp4").exists()
    assert not (config.resolved_storage_dir / "recordings" / f"session-{session_id}").exists()
    assert not runtime.progressive.session_dir(session_id).exists()


def test_end_of_match_falls_back_to_the_whole_file_if_the_server_keeps_missing_chunks(tmp_path: Path) -> None:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    runtime.api = FakeApi()
    runtime.api.finalize_error = AgentApiError("409: Faltan 1 partes del partido")
    session_id = "00000000-0000-0000-0000-0000000000ee"
    match = config.resolved_storage_dir / "recordings" / f"session-{session_id}.mp4"
    match.parent.mkdir(parents=True)
    match.write_bytes(b"mp4")
    runtime.progressive._save(session_id, {"next_segment": 12, "next_index": 1, "rotation_degrees": 0})
    assert runtime._queue_finished_recording(match, session_id)

    for _ in range(runtime.FINALIZE_ATTEMPTS_BEFORE_WHOLE_UPLOAD):
        runtime.flush_media_outbox()

    assert ("recording", None) in runtime.api.uploads
    assert runtime.outbox.pending_media_count() == 0
