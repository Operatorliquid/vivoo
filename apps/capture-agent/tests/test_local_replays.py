import os
import threading
import time
import urllib.request
from pathlib import Path

from local.server import serve_local_agent
from runtime.replays import GIB, LocalReplays

SESSION_A = "11111111-1111-4111-8111-111111111111"
SESSION_B = "22222222-2222-4222-8222-222222222222"
SESSION_C = "33333333-3333-4333-8333-333333333333"


def write(root: Path, session_id: str, size: int, age_hours: float = 0.0) -> Path:
    path = root / "recordings" / f"session-{session_id}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    moment = time.time() - age_hours * 3600
    os.utime(path, (moment, moment))
    return path


def test_lists_newest_first_and_rejects_unsafe_ids(tmp_path: Path) -> None:
    write(tmp_path, SESSION_A, 10, age_hours=2)
    write(tmp_path, SESSION_B, 20, age_hours=1)
    (tmp_path / "recordings" / "session-not-a-uuid.mp4").write_bytes(b"x")
    replays = LocalReplays(tmp_path)
    assert [item["session_id"] for item in replays.list()] == [SESSION_B, SESSION_A]
    assert replays.path_for(SESSION_A) is not None
    assert replays.path_for("../agent-state") is None
    assert replays.path_for(SESSION_C) is None


def test_prune_by_age_and_size_but_never_pending_uploads(tmp_path: Path) -> None:
    old_pending = write(tmp_path, SESSION_A, 600, age_hours=72)
    old = write(tmp_path, SESSION_B, 600, age_hours=60)
    recent = write(tmp_path, SESSION_C, 600, age_hours=1)
    replays = LocalReplays(tmp_path, max_bytes=10 * GIB, max_age_hours=48, min_free_bytes=0)
    assert replays.prune(protected=[old_pending]) == [old]
    assert old_pending.exists() and recent.exists()

    budget = LocalReplays(tmp_path, max_bytes=700, max_age_hours=1000, min_free_bytes=0)
    budget.prune(protected=[old_pending])
    assert old_pending.exists()  # pending upload survives even over budget
    assert not recent.exists()  # the oldest unprotected replay goes first


def test_local_server_streams_replays_with_ranges(tmp_path: Path) -> None:
    path = write(tmp_path, SESSION_A, 0)
    path.write_bytes(bytes(range(256)) * 8)

    class Runtime:
        replays = LocalReplays(tmp_path)

        def runtime(self, camera_id):
            return self

    server = serve_local_agent(Runtime(), port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        listing = urllib.request.urlopen(f"{base}/v1/replays").read()
        assert SESSION_A.encode() in listing
        full = urllib.request.urlopen(f"{base}/v1/replays/{SESSION_A}.mp4")
        assert full.status == 200 and len(full.read()) == 2048
        partial = urllib.request.urlopen(urllib.request.Request(
            f"{base}/v1/replays/{SESSION_A}.mp4", headers={"Range": "bytes=256-511"},
        ))
        assert partial.status == 206
        assert partial.headers["Content-Range"] == "bytes 256-511/2048"
        assert partial.read() == bytes(range(256))
        try:
            urllib.request.urlopen(f"{base}/v1/replays/{SESSION_B}.mp4")
            raise AssertionError("missing replay must be 404")
        except urllib.error.HTTPError as error:
            assert error.code == 404
    finally:
        server.shutdown()


def test_uploaded_match_stays_for_replay_but_highlight_sources_are_removed(tmp_path: Path) -> None:
    from config import AgentConfig, CameraConfig
    from runtime.agent import LocalAgentRuntime

    config = AgentConfig(
        agent_token="token", storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="camera.local"),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    recording = write(tmp_path / "media", SESSION_A, 100)
    source = tmp_path / "media" / "highlight-sources" / "clip.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"clip")
    runtime.outbox.enqueue_media(upload_id="recording:a", session_id=SESSION_A, media_type="recording",
                                 content_type="video/mp4", local_source_path=recording)
    runtime.outbox.enqueue_media(upload_id="source:b", session_id=SESSION_A, media_type="highlight_source",
                                 content_type="video/mp4", local_source_path=source)

    class Api:
        def upload_resumable(self, session_id, media_type, content_type, path):
            return {"storage_key": f"{media_type}/{path.name}"}

    runtime.api = Api()
    assert runtime.flush_media_outbox() is True
    assert recording.exists()
    assert not source.exists()
    assert [item["session_id"] for item in runtime.replays.list()] == [SESSION_A]
