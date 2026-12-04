"""Skeletons of doubtful and confirmed gestures, sent by the club computers.

Each sample is the pose of one player (17 points, no picture) for the couple of
seconds around a moment the detector had to judge: a highlight it made, a doubt
it sent to the second look, and what the second look saw in the recording.
They are the examples a "gesture judge" is trained with, so that a smash and a
celebration are told apart by the whole movement and not by a stopwatch.

Kept as one JSON line per sample, per camera and per day, for 60 days.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
from typing import Any

from config import settings

MAX_SAMPLES_PER_REQUEST = 12
MAX_SAMPLE_BYTES = 60_000
MAX_DAY_BYTES = 60_000_000      # per camera and day: a full club day stays far below
KEEP_DAYS = 60
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


class GestureSampleLog:
    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._last_prune: datetime | None = None

    @property
    def root(self) -> Path:
        return self._root or Path(settings.local_media_root) / ".gesture-samples"

    def append(self, camera_id: str, samples: list[Any], now: datetime | None = None) -> int:
        """Store the well-formed samples; returns how many were kept. Never raises."""
        now = now or datetime.now(timezone.utc)
        lines: list[str] = []
        for sample in samples[:MAX_SAMPLES_PER_REQUEST]:
            if not isinstance(sample, dict) or not isinstance(sample.get("frames"), list):
                continue
            try:
                line = json.dumps({"received_at": now.isoformat(timespec="seconds"), **sample}, separators=(",", ":"))
            except (TypeError, ValueError):
                continue
            if len(line) <= MAX_SAMPLE_BYTES:
                lines.append(line)
        if not lines:
            return 0
        with self._lock:
            try:
                directory = self.root / (_SAFE_ID.sub("_", camera_id)[:80] or "camera")
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{now:%Y-%m-%d}.jsonl"
                if path.exists() and path.stat().st_size > MAX_DAY_BYTES:
                    return 0
                with path.open("a", encoding="utf-8") as log:
                    log.write("\n".join(lines) + "\n")
                self._prune(now)
            except OSError:
                return 0
        return len(lines)

    def _prune(self, now: datetime) -> None:
        if self._last_prune is not None and (now - self._last_prune).total_seconds() < 12 * 3600:
            return
        self._last_prune = now
        limit = f"{now - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
        for path in self.root.glob("*/*.jsonl"):
            if path.stem < limit:
                path.unlink(missing_ok=True)


gesture_samples = GestureSampleLog()
