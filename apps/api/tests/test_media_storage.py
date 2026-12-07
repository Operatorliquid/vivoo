from fastapi import HTTPException
import asyncio
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import services.media_storage as media_storage_module
from domain.schemas import PresignUploadRequest
from services.media_storage import MediaStorage


async def chunks(value: bytes):
    yield value


def test_delete_removes_local_media(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    target = tmp_path / "highlights" / "clip.mp4"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"video")

    MediaStorage().delete("highlights/clip.mp4")

    assert not target.exists()


def test_delete_uses_the_configured_s3_bucket(monkeypatch) -> None:
    calls: list[dict[str, str]] = []

    class FakeS3Client:
        def head_object(self, **payload):
            assert payload == {"Bucket": "courtvision-media", "Key": "highlights/clip.mp4"}
            return {"VersionId": "version-01"}

        def delete_object(self, **payload) -> None:
            calls.append(payload)

    fake_boto3 = SimpleNamespace(client=lambda service, region_name, **_options: FakeS3Client())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root="/unused", s3_media_bucket="courtvision-media", aws_region="sa-east-1"),
    )

    MediaStorage().delete("highlights/clip.mp4")

    assert calls == [{"Bucket": "courtvision-media", "Key": "highlights/clip.mp4", "VersionId": "version-01"}]


def test_delete_rejects_unsafe_storage_keys() -> None:
    with pytest.raises(ValueError):
        MediaStorage().delete("../outside.mp4")


def test_exists_reads_local_storage(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    target = tmp_path / "sessions" / "match.mp4"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"video")

    assert MediaStorage().exists("sessions/match.mp4") is True
    assert MediaStorage().exists("sessions/missing.mp4") is False


def test_completed_upload_requires_matching_checksum(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    content = b"verified-video"
    checksum = hashlib.sha256(content).hexdigest()
    target = tmp_path / "sessions" / checksum
    target.parent.mkdir(parents=True)
    target.write_bytes(content)

    assert MediaStorage().completed_upload_exists(f"sessions/{checksum}") is True
    target.write_bytes(b"corrupted")
    assert MediaStorage().completed_upload_exists(f"sessions/{checksum}") is False


def test_s3_playback_uses_a_short_lived_private_redirect(monkeypatch) -> None:
    calls: list[tuple[str, dict, int]] = []

    class FakeS3Client:
        def generate_presigned_url(self, operation, Params, ExpiresIn):
            calls.append((operation, Params, ExpiresIn))
            return "https://signed.example/private-video"

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda service, region_name, **_options: FakeS3Client()))
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(
            local_media_root="/unused",
            s3_media_bucket="courtvision-private",
            aws_region="sa-east-1",
            presign_ttl_seconds=300,
            playback_ttl_seconds=21600,
        ),
    )

    response = MediaStorage().playback_response("sessions/one/recording/video.mp4", "partido.mp4")

    assert response.status_code == 307
    assert response.headers["location"] == "https://signed.example/private-video"
    assert response.headers["cache-control"] == "private, no-store"
    assert calls[0][0] == "get_object"
    assert calls[0][1]["Bucket"] == "courtvision-private"
    assert calls[0][2] == 21600


def test_resumable_upload_recovers_parts_and_completion_is_idempotent(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    storage = MediaStorage()
    storage.part_size = 4
    content = b"professional-video"
    checksum = hashlib.sha256(content).hexdigest()
    request = PresignUploadRequest(
        session_id=UUID("00000000-0000-0000-0000-000000000001"),
        media_type="recording",
        content_type="video/mp4",
        size_bytes=len(content),
        checksum=checksum,
    )

    reservation = storage.start_resumable(request, "camera-01")
    asyncio.run(storage.save_resumable_part(reservation["upload_id"], 1, chunks(content[:4])))
    resumed = storage.start_resumable(request, "camera-01")
    assert resumed["received_parts"] == [1]

    for number, offset in enumerate(range(4, len(content), 4), start=2):
        asyncio.run(storage.save_resumable_part(reservation["upload_id"], number, chunks(content[offset:offset + 4])))
    storage.complete_resumable(reservation["upload_id"], reservation["storage_key"], len(content), checksum)
    storage.complete_resumable(reservation["upload_id"], reservation["storage_key"], len(content), checksum)

    target = tmp_path / reservation["storage_key"]
    assert target.read_bytes() == content
    assert storage.start_resumable(request, "camera-01")["received_parts"] == [1, 2, 3, 4, 5]

    # Once the worker published (and removed) the raw upload, a late retry of
    # the completion is reported as already processed, never as a crash.
    target.unlink()
    with pytest.raises(HTTPException) as gone:
        storage.complete_resumable(reservation["upload_id"], reservation["storage_key"], len(content), checksum)
    assert gone.value.status_code == 410


def test_s3_client_signs_with_v4_on_the_regional_endpoint(monkeypatch) -> None:
    botocore = pytest.importorskip("botocore")
    import boto3

    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(s3_media_bucket="vivoo-media", aws_region="sa-east-1"),
    )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    url = media_storage_module._s3_client().generate_presigned_url(
        "get_object", Params={"Bucket": "vivoo-media", "Key": "highlights/one.mp4"}, ExpiresIn=60,
    )
    assert botocore and boto3
    assert url.startswith("https://vivoo-media.s3.sa-east-1.amazonaws.com/highlights/one.mp4?")
    assert "X-Amz-Signature=" in url


def test_a_completion_retry_while_the_match_is_still_being_joined_waits(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    storage = MediaStorage()
    storage.part_size = 4
    content = b"long-match"
    checksum = hashlib.sha256(content).hexdigest()
    request = PresignUploadRequest(
        session_id=UUID("00000000-0000-0000-0000-000000000002"), media_type="recording",
        content_type="video/mp4", size_bytes=len(content), checksum=checksum,
    )
    reservation = storage.start_resumable(request, "camera-01")
    for number, offset in enumerate(range(0, len(content), 4), start=1):
        asyncio.run(storage.save_resumable_part(reservation["upload_id"], number, chunks(content[offset:offset + 4])))
    lock = tmp_path / ".uploads" / reservation["upload_id"] / ".completing"
    lock.touch()

    with pytest.raises(HTTPException) as busy:
        storage.complete_resumable(reservation["upload_id"], reservation["storage_key"], len(content), checksum)
    assert busy.value.status_code == 409

    lock.unlink()
    storage.complete_resumable(reservation["upload_id"], reservation["storage_key"], len(content), checksum)
    assert (tmp_path / reservation["storage_key"]).read_bytes() == content


def test_thumbnail_is_served_as_a_picture_and_missing_ones_are_a_404(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(local_media_root=str(tmp_path), s3_media_bucket="", aws_region="us-east-1"),
    )
    storage = MediaStorage()
    with pytest.raises(HTTPException) as missing:
        storage.thumbnail_response("highlights/one.mp4")
    assert missing.value.status_code == 404

    picture = tmp_path / "thumbnails/highlights/one.jpg"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"jpg")
    response = storage.thumbnail_response("highlights/one.mp4")
    assert response.media_type == "image/jpeg"
    assert Path(response.path) == picture


def _presigned(monkeypatch, endpoint: str, region: str) -> str:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-key-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setattr(
        media_storage_module,
        "settings",
        SimpleNamespace(
            local_media_root="/unused", s3_media_bucket="vivoo-media", aws_region=region, s3_endpoint_url=endpoint,
            presign_ttl_seconds=300, playback_ttl_seconds=21600,
        ),
    )
    return MediaStorage().playback_response("sessions/one/recording/video.mp4", "partido.mp4").headers["location"]


def test_videos_outside_amazon_are_signed_for_that_store(monkeypatch) -> None:
    # Cloudflare R2 (or any S3-compatible store): the link goes to that endpoint with the
    # bucket in the path, which is the single origin the gateway allows for playback.
    url = _presigned(monkeypatch, "https://0123456789abcdef.r2.cloudflarestorage.com/", "auto")
    assert url.startswith("https://0123456789abcdef.r2.cloudflarestorage.com/vivoo-media/sessions/one/recording/video.mp4?")
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "amazonaws.com" not in url


def test_videos_on_amazon_keep_the_bucket_address(monkeypatch) -> None:
    url = _presigned(monkeypatch, "", "sa-east-1")
    assert url.startswith("https://vivoo-media.s3.sa-east-1.amazonaws.com/sessions/one/recording/video.mp4?")
