from __future__ import annotations

import re
import shutil
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

_SESSION = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GIB = 1024 ** 3


class LocalReplays:
    """Finished matches kept on the club computer for instant replay.

    The full match is assembled locally the moment it ends, so the club TV can
    play it right away instead of waiting for the upload and the cloud. Files
    stay after the upload until they are older than ``max_age_hours`` or the
    folder exceeds ``max_bytes``; recordings still waiting to be uploaded are
    never removed.
    """

    def __init__(
        self,
        storage_dir: Path,
        max_bytes: int = 40 * GIB,
        max_age_hours: float = 48.0,
        min_free_bytes: int = 8 * GIB,
    ) -> None:
        self.root = storage_dir / "recordings"
        self.max_bytes = max_bytes
        self.max_age_seconds = max_age_hours * 3600
        self.min_free_bytes = min_free_bytes

    @staticmethod
    def valid_session_id(session_id: str) -> bool:
        return bool(_SESSION.match(session_id))

    def path_for(self, session_id: str) -> Path | None:
        if not self.valid_session_id(session_id):
            return None
        path = self.root / f"session-{session_id}.mp4"
        return path if path.is_file() else None

    def _files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        files = []
        for path in self.root.glob("session-*.mp4"):
            if path.is_file() and self.valid_session_id(path.stem.removeprefix("session-")):
                files.append(path)
        return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)

    def list(self, limit: int = 20) -> list[dict[str, object]]:
        items = []
        for path in self._files()[:limit]:
            stat = path.stat()
            items.append({
                "session_id": path.stem.removeprefix("session-"),
                "size_bytes": stat.st_size,
                "finished_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
        return items

    def prune(self, protected: Iterable[Path] = (), now: float | None = None) -> list[Path]:
        """Delete the oldest replays beyond the age, size or free-disk limits."""
        now = time.time() if now is None else now
        keep = {Path(path).resolve() for path in protected}
        files = self._files()
        total = sum(path.stat().st_size for path in files)
        removed: list[Path] = []
        for path in reversed(files):  # oldest first
            if path.resolve() in keep:
                continue
            too_old = now - path.stat().st_mtime > self.max_age_seconds
            too_big = total > self.max_bytes
            low_disk = self._free_bytes() < self.min_free_bytes
            if not (too_old or too_big or low_disk):
                continue
            size = path.stat().st_size
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            removed.append(path)
        return removed

    def _free_bytes(self) -> int:
        try:
            return shutil.disk_usage(self.root if self.root.exists() else self.root.parent).free
        except OSError:
            return self.min_free_bytes
