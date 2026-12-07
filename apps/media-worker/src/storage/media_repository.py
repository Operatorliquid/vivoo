from __future__ import annotations

from pathlib import Path


class MediaRepository:
    def __init__(self, local_root: Path, s3_bucket: str = "", aws_region: str = "sa-east-1", endpoint_url: str = "") -> None:
        self.local_root = local_root
        self.s3_bucket = s3_bucket.strip()
        self.aws_region = aws_region
        # An S3-compatible store outside AWS (Cloudflare R2...). Empty = Amazon S3.
        self.endpoint_url = endpoint_url.strip().rstrip("/")

    def _client(self):
        import boto3

        if self.endpoint_url:
            return boto3.client("s3", region_name=self.aws_region, endpoint_url=self.endpoint_url)
        return boto3.client("s3", region_name=self.aws_region)

    @staticmethod
    def _safe_key(storage_key: str) -> Path:
        path = Path(storage_key)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Media storage key inválida")
        return path

    def materialize(self, storage_key: str) -> Path:
        relative = self._safe_key(storage_key)
        path = self.local_root / relative
        if not self.s3_bucket:
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._client().download_file(
            self.s3_bucket,
            relative.as_posix(),
            str(path),
        )
        return path

    def materialize_private(self, storage_key: str, owner: str) -> Path:
        """Download ``storage_key`` into a directory only ``owner`` uses."""
        relative = self._safe_key(storage_key)
        if not self.s3_bucket:
            return self.local_root / relative
        path = self.local_root / f".{owner}" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        self._client().download_file(
            self.s3_bucket,
            relative.as_posix(),
            str(path),
        )
        return path

    def working_path(self, storage_key: str) -> Path:
        path = self.local_root / self._safe_key(storage_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def publish(self, storage_key: str, local_path: Path) -> None:
        relative = self._safe_key(storage_key)
        if not self.s3_bucket:
            return
        self._client().upload_file(
            str(local_path),
            self.s3_bucket,
            relative.as_posix(),
            ExtraArgs={"ContentType": "image/jpeg" if relative.suffix == ".jpg" else "video/mp4"},
        )

    def delete(self, storage_key: str) -> None:
        relative = self._safe_key(storage_key)
        if self.s3_bucket:
            self._client().delete_object(
                Bucket=self.s3_bucket,
                Key=relative.as_posix(),
            )
        (self.local_root / relative).unlink(missing_ok=True)

    def release(self, *paths: Path) -> None:
        if not self.s3_bucket:
            return
        for path in paths:
            path.unlink(missing_ok=True)
