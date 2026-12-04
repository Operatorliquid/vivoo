"""Health history of the club computers.

Every heartbeat of the capture agent carries a small health report (processor
load, link to the camera, whether the computer was suspended). The latest one
is shown in the admin panel; this module keeps a sample per minute for two
weeks so a bad match can be explained afterwards with facts.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
from typing import Any

from config import settings

SAMPLE_SECONDS = 60
KEEP_DAYS = 14
MAX_HEALTH_BYTES = 16_000
# Shorter silences are a heartbeat or two lost on the way: not worth a notice.
SILENCE_SECONDS = 180

_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


def clean_health(health: object) -> dict[str, Any] | None:
    """The report as sent, unless it is not a small JSON object."""
    if not isinstance(health, dict):
        return None
    try:
        if len(json.dumps(health)) > MAX_HEALTH_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    return health


def _parse(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def describe_duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def explain_silence(
    silence_started_at: datetime, received_at: datetime, health: dict[str, Any] | None,
) -> tuple[str, str] | None:
    """Why the club computer was silent, in words for the club owner.

    Returns ``(cause, detail)`` where ``cause`` is one of ``suspended``,
    ``restarted``, ``closed`` or ``offline``; ``None`` when the computer does
    not report its health yet (older app).
    """
    if not health:
        return None
    gap = (received_at - silence_started_at).total_seconds()
    window_start = silence_started_at - timedelta(seconds=120)
    stalls = [item for item in health.get("stalls") or [] if isinstance(item, dict)]
    frozen = 0.0
    for stall in stalls:
        at = _parse(stall.get("at"))
        if at is not None and at >= window_start:
            try:
                frozen = max(frozen, float(stall.get("seconds") or 0))
            except (TypeError, ValueError):
                continue
    if frozen >= gap * 0.5:
        suspended = any(
            isinstance(item, dict) and item.get("type") == "suspend"
            and (_parse(item.get("at")) or received_at) >= window_start
            for item in health.get("power_events") or []
        )
        return (
            "suspended",
            "Windows suspendió la computadora: no se grabó en ese tiempo." if suspended
            else "La computadora quedó suspendida o congelada: no se grabó en ese tiempo.",
        )

    def number(name: str) -> float | None:
        try:
            return float(health[name])
        except (KeyError, TypeError, ValueError):
            return None

    agent_uptime, system_uptime = number("agent_uptime_seconds"), number("system_uptime_seconds")
    if system_uptime is not None and system_uptime < gap + 120:
        return "restarted", "La computadora se apagó o se reinició: no se grabó en ese tiempo."
    if agent_uptime is not None and agent_uptime < gap + 60:
        return "closed", "vivoo estuvo cerrado en la computadora: no se grabó en ese tiempo."
    return "offline", "La computadora siguió encendida pero sin internet. Lo grabado se sube al volver la conexión."


class HealthLog:
    """One JSON line per minute and per camera, kept for two weeks."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._last_sample: dict[str, datetime] = {}
        self._last_prune: datetime | None = None

    @property
    def root(self) -> Path:
        return self._root or Path(settings.local_media_root) / ".health"

    def _directory(self, camera_id: str) -> Path:
        return self.root / (_SAFE_ID.sub("_", camera_id)[:80] or "camera")

    def record(self, camera_id: str, entry: dict[str, Any], now: datetime, force: bool = False) -> bool:
        """Append ``entry``; at most one per minute unless ``force`` (events)."""
        with self._lock:
            last = self._last_sample.get(camera_id)
            if not force and last is not None and (now - last).total_seconds() < SAMPLE_SECONDS:
                return False
            if not force:
                self._last_sample[camera_id] = now
            try:
                directory = self._directory(camera_id)
                directory.mkdir(parents=True, exist_ok=True)
                with (directory / f"{now:%Y-%m-%d}.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"at": now.isoformat(timespec="seconds"), **entry}) + "\n")
                self._prune(now)
            except (OSError, TypeError, ValueError):
                return False  # the history must never cost a heartbeat
            return True

    def _prune(self, now: datetime) -> None:
        if self._last_prune is not None and (now - self._last_prune).total_seconds() < 6 * 3600:
            return
        self._last_prune = now
        oldest = f"{now - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
        for path in self.root.glob("*/*.jsonl"):
            if path.stem < oldest:
                path.unlink(missing_ok=True)

    def read(self, camera_id: str, since: datetime, limit: int = 3000) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        directory = self._directory(camera_id)
        first = f"{since:%Y-%m-%d}"
        for path in sorted(directory.glob("*.jsonl")):
            if path.stem < first:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                at = _parse(entry.get("at"))
                if at is not None and at >= since:
                    entries.append(entry)
        return entries[-limit:]


health_log = HealthLog()
