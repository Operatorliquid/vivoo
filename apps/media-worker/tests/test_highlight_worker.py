from pathlib import Path
from uuid import UUID

from jobs.highlight_worker import HighlightWorker


class FakeApi:
    def __init__(self):
        self.completed = []
        self.deliveries = []

    def lease_next_job(self, lane="main"):
        return {
            "job_id": "00000000-0000-0000-0000-000000000001",
            "source_storage_key": "segments/source.mp4",
            "output_storage_key": "highlights/output.mp4",
            "duration_seconds": 30,
        }

    def complete_job(self, job_id, succeeded, output_storage_key=None, error=None, video_codec=None):
        self.completed.append((job_id, succeeded, output_storage_key, error))
        self.codecs = getattr(self, "codecs", []) + [video_codec]

    def report_delivery(self, job_id, phone_e164, display_name, succeeded, error=None):
        self.deliveries.append((job_id, phone_e164, display_name, succeeded, error))


def test_worker_reports_failed_source_without_crashing(tmp_path: Path):
    api = FakeApi()
    assert HighlightWorker(api, tmp_path).process_once() is True
    assert api.completed[0][1] is False
    assert "Media fuente no encontrada" in api.completed[0][3]


def test_delivery_failure_stays_queued_instead_of_losing_the_message(tmp_path: Path):
    api = FakeApi()
    api.lease_next_job = lambda: None
    worker = HighlightWorker(api, tmp_path, evolution=None, public_media_base_url="http://api")
    worker.delivery_outbox.enqueue(
        "00000000-0000-0000-0000-000000000001", "highlight-1", "+5491155550118",
        "José", "http://api/highlight", "Listo", "vivoo-owner",
    )

    assert worker.process_once() is True
    assert worker.delivery_outbox.pending_count() == 1
    assert api.deliveries == []


def test_full_recording_is_watermarked_before_becoming_available(tmp_path: Path, monkeypatch):
    api = FakeApi()
    api.lease_next_job = lambda: {
        "job_id": "00000000-0000-0000-0000-000000000002",
        "job_type": "watermark_recording",
        "resource_id": "00000000-0000-0000-0000-000000000003",
        "source_storage_key": "sessions/one/recording/source.mp4",
        "output_storage_key": "recordings/one.mp4",
        "duration_seconds": 0,
    }
    source = tmp_path / "sessions/one/recording/source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"raw-match")

    def fake_watermark(request, burn_watermark=False):
        request.output_path.parent.mkdir(parents=True, exist_ok=True)
        request.output_path.write_bytes(b"vivoo-watermarked-match")
        return request.output_path

    monkeypatch.setattr("jobs.highlight_worker.watermark_recording", fake_watermark)

    assert HighlightWorker(api, tmp_path).process_once() is True
    assert api.completed[0][1:3] == (True, "recordings/one.mp4")
    assert not source.exists()
    assert (tmp_path / "recordings/one.mp4").read_bytes() == b"vivoo-watermarked-match"


def test_full_recording_reports_the_published_codec(tmp_path: Path, monkeypatch):
    api = FakeApi()
    api.lease_next_job = lambda lane="main": {
        "job_id": "00000000-0000-0000-0000-000000000004",
        "job_type": "watermark_recording",
        "resource_id": "00000000-0000-0000-0000-000000000005",
        "source_storage_key": "sessions/two/recording/source.mp4",
        "output_storage_key": "recordings/two.mp4",
        "duration_seconds": 0,
    }
    source = tmp_path / "sessions/two/recording/source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"raw-match")
    monkeypatch.setattr("jobs.highlight_worker.video_codec", lambda path: "hevc")

    def fake_watermark(request, burn_watermark=False):
        request.output_path.parent.mkdir(parents=True, exist_ok=True)
        request.output_path.write_bytes(b"4k")
        return request.output_path

    monkeypatch.setattr("jobs.highlight_worker.watermark_recording", fake_watermark)
    assert HighlightWorker(api, tmp_path).process_once() is True
    assert api.completed[0][1] is True
    assert api.codecs == ["hevc"]


def test_background_lane_builds_the_1080p_copy_without_touching_deliveries(tmp_path: Path, monkeypatch):
    api = FakeApi()
    leased = []

    def lease(lane="main"):
        leased.append(lane)
        return {
            "job_id": "00000000-0000-0000-0000-000000000006",
            "job_type": "fallback_recording",
            "resource_id": "00000000-0000-0000-0000-000000000007",
            "source_storage_key": "recordings/three.mp4",
            "output_storage_key": "recordings/three-1080p.mp4",
            "duration_seconds": 0,
        }

    api.lease_next_job = lease
    source = tmp_path / "recordings/three.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"4k")

    def fake_fallback(request):
        request.output_path.write_bytes(b"1080p")
        return request.output_path

    monkeypatch.setattr("jobs.highlight_worker.transcode_recording_fallback", fake_fallback)
    worker = HighlightWorker(api, tmp_path)
    worker.delivery_outbox.enqueue(
        "00000000-0000-0000-0000-000000000001", "highlight-1", "+5491155550118",
        "José", "http://api/highlight", "Listo", "vivoo-owner",
    )
    assert worker.process_once("background") is True
    assert leased == ["background"]
    assert api.completed[0][1:3] == (True, "recordings/three-1080p.mp4")
    assert source.exists()  # the published 4K match is never deleted by its copy
    assert worker.delivery_outbox.pending_count() == 1
    assert worker.active_job_ids == []


def test_progressive_recording_is_joined_from_its_chunks(tmp_path: Path):
    import shutil
    import subprocess

    import pytest

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg no disponible")
    keys = []
    for index in range(3):
        key = f"sessions/one/recording_chunk/{index}"
        path = tmp_path / key
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
            "-i", "testsrc=size=320x240:rate=10", "-t", "2", "-c:v", "libx264",
            "-f", "mpegts", str(path),
        ], check=True)
        keys.append(key)
    api = FakeApi()
    api.lease_next_job = lambda: {
        "job_id": "00000000-0000-0000-0000-000000000009",
        "job_type": "watermark_recording",
        "resource_id": "00000000-0000-0000-0000-000000000010",
        "source_storage_key": "sessions/one/recording/progressive",
        "source_chunk_keys": keys,
        "rotation_degrees": 0,
        "output_storage_key": "recordings/one.mp4",
        "duration_seconds": 0,
    }

    assert HighlightWorker(api, tmp_path).process_once() is True

    assert api.completed[0][1] is True, api.completed
    output = tmp_path / "recordings/one.mp4"
    duration = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(output)],
        check=True, capture_output=True, text=True,
    ).stdout)
    assert 5.5 <= duration <= 6.5
    # The chunks are removed once the match is published.
    assert not any((tmp_path / key).exists() for key in keys)
    assert not (tmp_path / "recordings/00000000-0000-0000-0000-000000000010.joined.mp4").exists()


def test_background_transcode_is_frozen_while_foreground_work_runs():
    import subprocess
    import threading
    import time

    from clipping import highlight_processor as processor

    def state(pid: int) -> str:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]

    runner = threading.Thread(target=processor._run_background, args=(["sleep", "1.2"], 30, "prueba"))
    processor.hold_background()
    try:
        runner.start()
        for _ in range(50):
            if processor._background["process"] is not None:
                break
            time.sleep(0.02)
        pid = processor._background["process"].pid
        time.sleep(0.2)
        assert state(pid) == "T"  # stopped
    finally:
        processor.release_background()
    time.sleep(0.2)
    assert state(pid) in {"S", "R"}
    runner.join(timeout=10)
    assert processor._background["process"] is None
    assert subprocess.run(["true"]).returncode == 0


def test_teammates_are_told_who_added_them():
    from jobs.highlight_worker import delivery_caption

    assert delivery_caption({"display_name": "Martín"}) == "Hola Martín, tu highlight de vivoo ya está listo."
    assert delivery_caption({"display_name": "Juan", "invited_by": "Martín"}) == (
        "Hola Juan, Martín te sumó a su partido en vivoo. Acá va tu highlight."
    )
    assert delivery_caption({"display_name": "Jugador 3", "invited_by": "Martín"}).startswith("Hola, Martín te sumó")


def test_published_video_gets_a_small_thumbnail(tmp_path: Path):
    import shutil
    import subprocess

    import pytest

    from clipping.highlight_processor import make_thumbnail, thumbnail_key

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg no disponible")
    video = tmp_path / "recordings/one.mp4"
    video.parent.mkdir(parents=True)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
        "-i", "testsrc=size=1920x1080:rate=10", "-t", "3", "-c:v", "libx264", str(video),
    ], check=True)
    key = thumbnail_key("recordings/one.mp4")
    assert key == "thumbnails/recordings/one.jpg"
    output = make_thumbnail(video, tmp_path / key)
    size = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(output)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert size == "640,360"
    assert output.stat().st_size < 200_000
