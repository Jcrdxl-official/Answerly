from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass


_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    model_name: str
    enabled: bool
    device_id: str | None
    key_prefix: str
    created_at: int
    updated_at: int


class AccountStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    api_key_hash TEXT NOT NULL UNIQUE,
                    key_prefix TEXT NOT NULL,
                    model_name TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    device_id TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            self._conn.commit()

    @staticmethod
    def hash_key(api_key: str) -> str:
        return hashlib.sha256(api_key.encode("utf-8")).hexdigest()

    @staticmethod
    def generate_key() -> str:
        return f"ak-{secrets.token_urlsafe(32)}"

    @staticmethod
    def validate_name(value: str, field: str = "name") -> str:
        value = value.strip()
        if not _NAME_RE.fullmatch(value):
            raise ValueError(f"{field} must use 1-64 letters, numbers, '.', '_' or '-'")
        return value

    @staticmethod
    def validate_model_name(value: str) -> str:
        return AccountStore.validate_name(value, "model_name")

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])

    def ensure_legacy_accounts(self, api_keys: set[str], model_id: str) -> None:
        if self.count() > 0:
            return
        for index, api_key in enumerate(sorted(api_keys)):
            if not api_key:
                continue
            model_name = model_id if index == 0 else f"{model_id}-{index + 1}"
            if self.find_by_key(api_key) is not None:
                continue
            while self.find_by_model(model_name) is not None:
                index += 1
                model_name = f"{model_id}-{index + 1}"
            self.create(
                name=f"legacy-{index + 1}",
                model_name=model_name,
                api_key=api_key,
            )

    def create(
        self,
        *,
        name: str,
        model_name: str,
        api_key: str | None = None,
        device_id: str | None = None,
    ) -> tuple[Account, str]:
        name = self.validate_name(name)
        model_name = self.validate_model_name(model_name)
        api_key = api_key or self.generate_key()
        if not api_key.strip():
            raise ValueError("api_key must not be empty")
        now = int(time.time())
        account_id = str(uuid.uuid4())
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO accounts
                        (id, name, api_key_hash, key_prefix, model_name, enabled,
                         device_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        account_id,
                        name,
                        self.hash_key(api_key),
                        api_key[:10],
                        model_name,
                        device_id,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError("api_key or model_name already exists") from exc
        account = self.get(account_id)
        assert account is not None
        return account, api_key

    def list(self) -> list[Account]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
        return [self._row(row) for row in rows]

    def get(self, account_id: str) -> Account | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        return self._row(row) if row is not None else None

    def find_by_key(self, api_key: str) -> Account | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE api_key_hash = ?",
                (self.hash_key(api_key),),
            ).fetchone()
        return self._row(row) if row is not None else None

    def find_by_model(self, model_name: str) -> Account | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE model_name = ?", (model_name,)
            ).fetchone()
        return self._row(row) if row is not None else None

    def update(
        self,
        account_id: str,
        *,
        name: str,
        model_name: str,
        enabled: bool,
        device_id: str | None,
    ) -> Account:
        name = self.validate_name(name)
        model_name = self.validate_model_name(model_name)
        now = int(time.time())
        try:
            with self._lock:
                cursor = self._conn.execute(
                    """
                    UPDATE accounts
                    SET name = ?, model_name = ?, enabled = ?, device_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, model_name, int(enabled), device_id or None, now, account_id),
                )
                if cursor.rowcount == 0:
                    raise KeyError(account_id)
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError("model_name already exists") from exc
        account = self.get(account_id)
        assert account is not None
        return account

    def regenerate_key(self, account_id: str) -> tuple[Account, str]:
        api_key = self.generate_key()
        now = int(time.time())
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE accounts
                SET api_key_hash = ?, key_prefix = ?, updated_at = ?
                WHERE id = ?
                """,
                (self.hash_key(api_key), api_key[:10], now, account_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(account_id)
            self._conn.commit()
        account = self.get(account_id)
        assert account is not None
        return account, api_key

    def delete(self, account_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM accounts WHERE id = ?", (account_id,)
            )
            self._conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _row(row: sqlite3.Row) -> Account:
        return Account(
            id=row["id"],
            name=row["name"],
            model_name=row["model_name"],
            enabled=bool(row["enabled"]),
            device_id=row["device_id"],
            key_prefix=row["key_prefix"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
