"""Platform-wide settings owned by vivoo administrators.

Stored in Postgres when DATABASE_URL is set (table created on first use),
otherwise in memory (tests, local development).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any

# One WhatsApp number for every club, connected by vivoo from the admin panel.
SHARED_WHATSAPP_INSTANCE = os.getenv("WHATSAPP_SHARED_INSTANCE", "vivoo-whatsapp").strip() or "vivoo-whatsapp"
MIN_KEY_LENGTH = 6
_KEY_ITERATIONS = 200_000


class PlatformSettings:
    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = (database_url if database_url is not None else os.getenv("DATABASE_URL", "")).strip()
        self._memory: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._initialized = False
        self._attempts: dict[str, list[float]] = {}

    # -- storage -------------------------------------------------------------
    def _connect(self):
        import psycopg

        return psycopg.connect(self.database_url)

    def _ensure_table(self) -> None:
        if self._initialized or not self.database_url:
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS courtvision_platform_settings (
                    key text PRIMARY KEY,
                    value jsonb NOT NULL,
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        self._initialized = True

    def get(self, key: str, default: Any = None) -> Any:
        if not self.database_url:
            with self._lock:
                return self._memory.get(key, default)
        self._ensure_table()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM courtvision_platform_settings WHERE key = %s", (key,)
            ).fetchone()
        if row is None:
            return default
        value = row[0]
        return json.loads(value) if isinstance(value, str) else value

    def set(self, key: str, value: Any) -> None:
        if not self.database_url:
            with self._lock:
                self._memory[key] = value
            return
        self._ensure_table()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO courtvision_platform_settings (key, value, updated_at)
                VALUES (%s, %s::jsonb, now())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                (key, json.dumps(value)),
            )

    # -- WhatsApp ------------------------------------------------------------
    def shared_whatsapp_enabled(self) -> bool:
        """True once vivoo connected its shared number (clubs then send through it)."""
        return bool(self.get("whatsapp_shared_enabled", False))

    def set_shared_whatsapp_enabled(self, enabled: bool) -> None:
        self.set("whatsapp_shared_enabled", bool(enabled))

    def whatsapp_paused(self, owner_id: str) -> bool:
        return bool(self.get(f"whatsapp_paused:{owner_id}", False))

    def set_whatsapp_paused(self, owner_id: str, paused: bool) -> None:
        self.set(f"whatsapp_paused:{owner_id}", bool(paused))

    # -- Video quality (per customer plan) -----------------------------------
    def video_quality(self, owner_id: str) -> str:
        """"4k": publish what the camera delivers. "1080p": everything at 1080p."""
        return "1080p" if self.get(f"video_quality:{owner_id}", "4k") == "1080p" else "4k"

    def set_video_quality(self, owner_id: str, quality: str) -> None:
        if quality not in {"4k", "1080p"}:
            raise ValueError("Calidad de video inválida")
        self.set(f"video_quality:{owner_id}", quality)

    def disconnect_key_configured(self) -> bool:
        return bool(self.get("whatsapp_disconnect_key"))

    def disconnect_key_updated_at(self) -> str | None:
        stored = self.get("whatsapp_disconnect_key") or {}
        return stored.get("updated_at") if isinstance(stored, dict) else None

    def set_disconnect_key(self, key: str) -> None:
        cleaned = key.strip()
        if len(cleaned) < MIN_KEY_LENGTH:
            raise ValueError(f"La clave debe tener al menos {MIN_KEY_LENGTH} caracteres")
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", cleaned.encode("utf-8"), bytes.fromhex(salt), _KEY_ITERATIONS).hex()
        self.set("whatsapp_disconnect_key", {
            "salt": salt,
            "hash": digest,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })

    def check_disconnect_key(self, key: str, requester: str) -> bool:
        """Constant-time check, limited to 5 attempts per 15 minutes per club."""
        now = time.monotonic()
        with self._lock:
            recent = [moment for moment in self._attempts.get(requester, []) if now - moment < 900]
            if len(recent) >= 5:
                self._attempts[requester] = recent
                raise PermissionError("Demasiados intentos. Probá de nuevo en 15 minutos.")
            recent.append(now)
            self._attempts[requester] = recent
        stored = self.get("whatsapp_disconnect_key")
        if not isinstance(stored, dict) or not stored.get("hash"):
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", key.strip().encode("utf-8"), bytes.fromhex(str(stored["salt"])), _KEY_ITERATIONS,
        ).hex()
        valid = hmac.compare_digest(digest, str(stored["hash"]))
        if valid:
            with self._lock:
                self._attempts.pop(requester, None)
        return valid


platform_settings = PlatformSettings()
