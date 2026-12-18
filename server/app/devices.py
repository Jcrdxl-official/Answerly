from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass


_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class Device:
    device_id: str
    enabled: bool
    key_prefix: str
    created_at: int
    updated_at: int


class DeviceStore:
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    device_key_hash TEXT NOT NULL UNIQUE,
                    key_prefix TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS legacy_device_imports (
                    device_id TEXT PRIMARY KEY,
                    imported_at INTEGER NOT NULL
                )
                """
            )
            self._conn.commit()

    @staticmethod
    def hash_key(device_key: str) -> str:
        return hashlib.sha256(device_key.encode("utf-8")).hexdigest()

    @staticmethod
    def generate_key() -> str:
        return f"dk-{secrets.token_urlsafe(32)}"

    @staticmethod
    def key_prefix(device_key: str) -> str:
        return device_key[:4] if len(device_key) > 4 else "****"

    @staticmethod
    def validate_id(device_id: str) -> str:
        device_id = device_id.strip()
        if not _DEVICE_ID_RE.fullmatch(device_id):
            raise ValueError("device_id must use 1-64 letters, numbers, '.', '_' or '-'")
        return device_id

    def import_legacy(self, device_keys: dict[str, str]) -> None:
        now = int(time.time())
        legacy_pairs = [
            (self.validate_id(device_id), device_key)
            for device_id, device_key in device_keys.items()
        ]
        try:
            with self._lock:
                for device_id, device_key in legacy_pairs:
                    imported = self._conn.execute(
                        "SELECT 1 FROM legacy_device_imports WHERE device_id = ?",
                        (device_id,),
                    ).fetchone()
                    if imported is not None:
                        continue
                    exists = self._conn.execute(
                        "SELECT 1 FROM devices WHERE device_id = ?", (device_id,)
                    ).fetchone()
                    if exists is None:
                        self._conn.execute(
                            """
                            INSERT INTO devices
                                (device_id, device_key_hash, key_prefix, enabled,
                                 created_at, updated_at)
                            VALUES (?, ?, ?, 1, ?, ?)
                            """,
                            (
                                device_id,
                                self.hash_key(device_key),
                                self.key_prefix(device_key),
                                now,
                                now,
                            ),
                        )
                    self._conn.execute(
                        "INSERT INTO legacy_device_imports (device_id, imported_at) VALUES (?, ?)",
                        (device_id, now),
                    )
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            with self._lock:
                self._conn.rollback()
            raise ValueError("legacy device keys must be unique") from exc

    def create(self, device_id: str) -> tuple[Device, str]:
        device_id = self.validate_id(device_id)
        device_key = self.generate_key()
        now = int(time.time())
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO devices
                        (device_id, device_key_hash, key_prefix, enabled, created_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (
                        device_id,
                        self.hash_key(device_key),
                        self.key_prefix(device_key),
                        now,
                        now,
                    ),
                )
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            with self._lock:
                self._conn.rollback()
            raise ValueError("device_id already exists") from exc
        device = self.get(device_id)
        assert device is not None
        return device, device_key

    def list(self) -> list[Device]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM devices ORDER BY created_at ASC, device_id ASC"
            ).fetchall()
        return [self._row(row) for row in rows]

    def get(self, device_id: str, *, enabled_only: bool = False) -> Device | None:
        query = "SELECT * FROM devices WHERE device_id = ?"
        if enabled_only:
            query += " AND enabled = 1"
        with self._lock:
            row = self._conn.execute(query, (device_id,)).fetchone()
        return self._row(row) if row is not None else None

    def authenticate(self, device_id: str, device_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT device_key_hash FROM devices WHERE device_id = ? AND enabled = 1",
                (device_id,),
            ).fetchone()
        return row is not None and hmac.compare_digest(
            row["device_key_hash"], self.hash_key(device_key)
        )

    def find_by_key(self, device_key: str) -> Device | None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM devices WHERE enabled = 1"
            ).fetchall()
        key_hash = self.hash_key(device_key)
        for row in rows:
            if hmac.compare_digest(row["device_key_hash"], key_hash):
                return self._row(row)
        return None

    def set_enabled(self, device_id: str, enabled: bool) -> Device | None:
        now = int(time.time())
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE devices SET enabled = ?, updated_at = ? WHERE device_id = ?",
                (int(enabled), now, device_id),
            )
            self._conn.commit()
        return self.get(device_id) if cursor.rowcount else None

    def regenerate_key(self, device_id: str) -> tuple[Device, str]:
        device_key = self.generate_key()
        now = int(time.time())
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE devices
                SET device_key_hash = ?, key_prefix = ?, updated_at = ?
                WHERE device_id = ?
                """,
                (self.hash_key(device_key), self.key_prefix(device_key), now, device_id),
            )
            self._conn.commit()
        if cursor.rowcount == 0:
            with self._lock:
                self._conn.rollback()
            raise KeyError(device_id)
        device = self.get(device_id)
        assert device is not None
        return device, device_key

    def delete(self, device_id: str) -> bool:
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "DELETE FROM devices WHERE device_id = ?", (device_id,)
                )
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            with self._lock:
                self._conn.rollback()
            raise ValueError("device is assigned to an API account") from exc
        return cursor.rowcount > 0

    @staticmethod
    def _row(row: sqlite3.Row) -> Device:
        return Device(
            device_id=row["device_id"],
            enabled=bool(row["enabled"]),
            key_prefix=row["key_prefix"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
