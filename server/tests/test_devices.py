import sqlite3

from app.accounts import AccountStore
from app.devices import DeviceStore


def test_device_keys_are_hashed_rotatable_and_disableable(tmp_path) -> None:
    path = str(tmp_path / "answerly.db")
    store = DeviceStore(path)
    device, key = store.create("phone-1")

    assert device.device_id == "phone-1"
    assert store.authenticate("phone-1", key)
    assert not store.authenticate("phone-1", "wrong")
    with sqlite3.connect(path) as connection:
        persisted = connection.execute(
            "SELECT device_key_hash FROM devices WHERE device_id = ?",
            ("phone-1",),
        ).fetchone()[0]
    assert persisted != key

    _, replacement = store.regenerate_key("phone-1")
    assert not store.authenticate("phone-1", key)
    assert store.authenticate("phone-1", replacement)
    store.set_enabled("phone-1", False)
    assert not store.authenticate("phone-1", replacement)


def test_legacy_device_import_does_not_overwrite_managed_key(tmp_path) -> None:
    store = DeviceStore(str(tmp_path / "answerly.db"))
    store.import_legacy({"phone-1": "legacy-key"})
    _, replacement = store.regenerate_key("phone-1")

    store.import_legacy({"phone-1": "legacy-key"})

    assert not store.authenticate("phone-1", "legacy-key")
    assert store.authenticate("phone-1", replacement)


def test_deleted_legacy_device_is_not_reimported_from_environment(tmp_path) -> None:
    store = DeviceStore(str(tmp_path / "answerly.db"))
    store.import_legacy({"phone-1": "legacy-key"})
    assert store.delete("phone-1")

    store.import_legacy({"phone-1": "legacy-key"})

    assert store.get("phone-1") is None


def test_legacy_account_schema_migrates_device_assignment_and_allows_shared_model(
    tmp_path,
) -> None:
    path = str(tmp_path / "answerly.db")
    devices = DeviceStore(path)
    devices.create("phone-1")
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE accounts (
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
        connection.execute(
            """
            INSERT INTO accounts
                (id, name, api_key_hash, key_prefix, model_name, enabled,
                 device_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, 1, 1)
            """,
            (
                "legacy-account",
                "legacy",
                AccountStore.hash_key("legacy-api-key"),
                "legacy-apik",
                "legacy-model",
                "phone-1",
            ),
        )

    accounts = AccountStore(path)
    accounts.migrate_legacy_device_assignments()
    legacy = accounts.find_by_key("legacy-api-key")
    assert legacy is not None
    assert legacy.device_ids == ("phone-1",)

    second, _ = accounts.create(
        name="second",
        device_ids=["phone-1"],
        api_key="second-api-key",
    )
    assert second.device_ids == ("phone-1",)


def test_assigned_device_cannot_be_deleted_until_unassigned(tmp_path) -> None:
    path = str(tmp_path / "answerly.db")
    devices = DeviceStore(path)
    devices.create("phone-1")
    accounts = AccountStore(path)
    account, _ = accounts.create(
        name="api",
        device_ids=["phone-1"],
        api_key="api-key",
    )

    try:
        devices.delete("phone-1")
    except ValueError as exc:
        assert "assigned" in str(exc)
    else:
        raise AssertionError("an assigned device must not be deleted")

    accounts.update(account.id, name="api", device_ids=[], enabled=True)
    assert devices.delete("phone-1")
