"""The worker reads and writes videos in the same store the API signs links for."""
import sys
from pathlib import Path
from types import SimpleNamespace

from storage.media_repository import MediaRepository


def test_the_worker_uses_the_configured_store(tmp_path: Path, monkeypatch) -> None:
    made: list[dict] = []
    moved: list[tuple] = []

    class FakeClient:
        def download_file(self, bucket, key, path):
            moved.append(("down", bucket, key)); Path(path).write_bytes(b"video")

        def upload_file(self, path, bucket, key, ExtraArgs):
            moved.append(("up", bucket, key, ExtraArgs["ContentType"]))

        def delete_object(self, Bucket, Key):
            moved.append(("delete", Bucket, Key))

    def client(service, **options):
        made.append({"service": service, **options})
        return FakeClient()

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client))

    outside = MediaRepository(tmp_path, "vivoo-media", "auto", "https://account.r2.cloudflarestorage.com/")
    local = outside.materialize("sessions/a/recording/match.mp4")
    outside.publish("sessions/a/highlights/clip.mp4", local)
    outside.delete("sessions/a/highlights/clip.mp4")
    assert all(call == {"service": "s3", "region_name": "auto", "endpoint_url": "https://account.r2.cloudflarestorage.com"} for call in made)
    assert moved == [
        ("down", "vivoo-media", "sessions/a/recording/match.mp4"),
        ("up", "vivoo-media", "sessions/a/highlights/clip.mp4", "video/mp4"),
        ("delete", "vivoo-media", "sessions/a/highlights/clip.mp4"),
    ]

    made.clear()
    MediaRepository(tmp_path, "vivoo-media", "sa-east-1").materialize("sessions/a/recording/match.mp4")
    assert made == [{"service": "s3", "region_name": "sa-east-1"}]      # Amazon: its own endpoint and the instance role
