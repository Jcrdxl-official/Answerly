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
    device_ids: tuple[str, ...]
    key_prefix: str
    created_at: int
    updated_at: int


class AccountStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    api_key_hash TEXT NOT NULL UNIQUE,
                    key_prefix TEXT NOT NULL,
                    model_name TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    device_id TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            self._remove_legacy_model_unique_locked()
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_devices (
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    device_id TEXT NOT NULL REFERENCES devices(device_id),
                    PRIMARY KEY (account_id, device_id)
                )
                """
            )
            self._conn.commit()

    def _remove_legacy_model_unique_locked(self) -> None:
        indexes = self._conn.execute("PRAGMA index_list(accounts)").fetchall()
        for index in indexes:
            if not index["unique"]:
                continue
            columns = self._conn.execute(
                f"PRAGMA index_info({index['name']})"
            ).fetchall()
            if [column["name"] for column in columns] != ["model_name"]:
                continue
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    """
                    CREATE TABLE accounts_new (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        api_key_hash TEXT NOT NULL UNIQUE,
                        key_prefix TEXT NOT NULL,
                        model_name TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        device_id TEXT,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT INTO accounts_new
                        (id, name, api_key_hash, key_prefix, model_name, enabled,
                         device_id, created_at, updated_at)
                    SELECT id, name, api_key_hash, key_prefix, model_name, enabled,
                           device_id, created_at, updated_at
                    FROM accounts
                    """
                )
                self._conn.execute("DROP TABLE accounts")
                self._conn.execute("ALTER TABLE accounts_new RENAME TO accounts")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            break

    @staticmethod
    def hash_key(api_key: str) -> str:
        return hashlib.sha256(api_key.encode("utf-8")).hexdigest()

    @staticmethod
    def generate_key() -> str:
        return f"ak-{secrets.token_urlsafe(32)}"

    @staticmethod
    def key_prefix(api_key: str) -> str:
        return api_key[:4] if len(api_key) > 4 else "****"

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

    def ensure_legacy_accounts(self, api_keys: set[str]) -> None:
        if self.count() > 0:
            return
        for index, api_key in enumerate(sorted(api_keys)):
            if not api_key or self.find_by_key(api_key) is not None:
                continue
            self.create(
                name=f"legacy-{index + 1}",
                device_ids=[],
                api_key=api_key,
            )

    def migrate_legacy_device_assignments(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO account_devices (account_id, device_id)
                SELECT accounts.id, accounts.device_id
                FROM accounts
                JOIN devices ON devices.device_id = accounts.device_id
                WHERE accounts.device_id IS NOT NULL AND accounts.device_id != ''
                """
            )
            self._conn.commit()

    def create(
        self,
        *,
        name: str,
        device_ids: list[str],
        api_key: str | None = None,
    ) -> tuple[Account, str]:
        name = self.validate_name(name)
        api_key = api_key or self.generate_key()
        if not api_key.strip():
            raise ValueError("api_key must not be empty")
        account_id = str(uuid.uuid4())
        now = int(time.time())
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO accounts
                        (id, name, api_key_hash, key_prefix, model_name, enabled,
                         device_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, '', 1, NULL, ?, ?)
                    """,
                    (
                        account_id,
                        name,
                        self.hash_key(api_key),
                        self.key_prefix(api_key),
                        now,
                        now,
                    ),
                )
                self._replace_device_ids_locked(account_id, device_ids)
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            with self._lock:
                self._conn.rollback()
            raise ValueError("api_key or device assignment already exists") from exc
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
        device_ids: list[str],
        enabled: bool,
    ) -> Account:
        name = self.validate_name(name)
        now = int(time.time())
        try:
            with self._lock:
                cursor = self._conn.execute(
                    """
                    UPDATE accounts
                    SET name = ?, enabled = ?, model_name = '', device_id = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, int(enabled), now, account_id),
                )
                if cursor.rowcount == 0:
                    self._conn.rollback()
                    raise KeyError(account_id)
                self._replace_device_ids_locked(account_id, device_ids)
                self._conn.commit()
        except sqlite3.IntegrityError as exc:
            with self._lock:
                self._conn.rollback()
            raise ValueError("device assignment does not exist") from exc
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
                (self.hash_key(api_key), self.key_prefix(api_key), now, account_id),
            )
            if cursor.rowcount == 0:
                self._conn.rollback()
                raise KeyError(account_id)
            self._conn.commit()
        account = self.get(account_id)
        assert account is not None
        return account, api_key

    def device_is_assigned(self, device_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM account_devices WHERE device_id = ? LIMIT 1",
                (device_id,),
            ).fetchone()
        return row is not None

    def delete(self, account_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM accounts WHERE id = ?", (account_id,)
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def _replace_device_ids_locked(self, account_id: str, device_ids: list[str]) -> None:
        self._conn.execute(
            "DELETE FROM account_devices WHERE account_id = ?", (account_id,)
        )
        self._conn.executemany(
            "INSERT INTO account_devices (account_id, device_id) VALUES (?, ?)",
            [(account_id, device_id) for device_id in dict.fromkeys(device_ids)],
        )

    def _row(self, row: sqlite3.Row) -> Account:
        with self._lock:
            device_rows = self._conn.execute(
                "SELECT device_id FROM account_devices WHERE account_id = ? ORDER BY device_id",
                (row["id"],),
            ).fetchall()
        return Account(
            id=row["id"],
            name=row["name"],
            model_name=row["model_name"],
            enabled=bool(row["enabled"]),
            device_id=row["device_id"],
            device_ids=tuple(item["device_id"] for item in device_rows),
            key_prefix=row["key_prefix"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
