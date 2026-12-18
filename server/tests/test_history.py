import os
import sqlite3

os.environ.setdefault("RELAY_API_KEYS", "test-api-key")
os.environ.setdefault("RELAY_DEVICE_KEYS", "test-device:test-device-key")
os.environ.setdefault("RELAY_TASK_TIMEOUT_SECONDS", "0.05")

import pytest
from fastapi.testclient import TestClient

from app.history import HistoryStore, conversation_key
from app.main import accounts, app, history


@pytest.fixture
def client() -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


def headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-api-key"}


def test_history_store_add_list_delete_clear(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    first = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "hi"}],
        response_content="hello",
        source="manual",
        device_id="test-device",
    )
    second = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "again"}],
        response_content=[{"type": "text", "text": "ok"}],
        source="auto_reply",
    )
    items = store.list()
    assert [item["id"] for item in items] == [second["id"], first["id"]]
    assert store.get(first["id"])["response"] == "hello"
    assert store.delete(first["id"]) is True
    assert store.get(first["id"]) is None
    assert store.clear() == 1
    assert store.list() == []


def test_history_store_merges_same_conversation(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    first = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "你好哦"}],
        response_content="不哥们",
    )
    second = store.add(
        model="answerly",
        request_messages=[
            {"role": "user", "content": "你好哦"},
            {"role": "assistant", "content": "不哥们"},
            {"role": "user", "content": "商丘"},
        ],
        response_content="ee",
    )
    items = store.list()
    assert len(items) == 1
    assert second["id"] == first["id"]
    assert items[0]["response"] == "ee"
    assert len(items[0]["messages"]) == 3
    assert items[0]["updated_at"] >= items[0]["created_at"]


def test_history_store_isolates_account_reads_and_mutations(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    legacy = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "unowned"}],
        response_content="legacy",
    )
    account_a_first = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account a first"}],
        response_content="a1",
        account_id="account-a",
    )
    account_b = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account b"}],
        response_content="b",
        account_id="account-b",
    )
    account_a_second = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account a second"}],
        response_content="a2",
        account_id="account-a",
    )

    account_a_items = store.list(account_id="account-a")
    assert {item["id"] for item in account_a_items} == {
        account_a_first["id"],
        account_a_second["id"],
    }
    assert [item["id"] for item in store.list(limit=1, offset=1, account_id="account-a")] == [
        account_a_items[1]["id"]
    ]
    assert [item["id"] for item in store.list(account_id="account-b")] == [account_b["id"]]
    assert store.get(account_b["id"], account_id="account-a") is None
    assert store.get(legacy["id"], account_id="account-a") is None
    assert store.delete(account_b["id"], account_id="account-a") is False
    assert store.delete(legacy["id"], account_id="account-a") is False

    assert store.clear(account_id="account-a") == 2
    assert store.get(account_b["id"], account_id="account-b") is not None
    assert store.get(legacy["id"], account_id=None) is not None


def test_account_followups_do_not_claim_legacy_history(tmp_path) -> None:
    path = str(tmp_path / "history.db")
    store = HistoryStore(path, limit=10)
    initial_messages = [{"role": "user", "content": "same topic"}]
    legacy = store.add(
        model="answerly",
        request_messages=initial_messages,
        response_content="legacy answer",
    )

    # Older unowned rows used the bare conversation hash before account prefixes.
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE chat_history SET conversation_key = ? WHERE id = ?",
            (conversation_key(initial_messages), legacy["id"]),
        )

    account_a_first = store.add(
        model="answerly",
        request_messages=initial_messages,
        response_content="account a answer",
        account_id="account-a",
    )
    account_a_followup = store.add(
        model="answerly",
        request_messages=initial_messages
        + [
            {"role": "assistant", "content": "account a answer"},
            {"role": "user", "content": "follow-up"},
        ],
        response_content="updated account a answer",
        account_id="account-a",
    )
    account_b = store.add(
        model="answerly",
        request_messages=initial_messages,
        response_content="account b answer",
        account_id="account-b",
    )

    assert account_a_first["id"] != legacy["id"]
    assert account_a_followup["id"] == account_a_first["id"]
    assert account_b["id"] not in {legacy["id"], account_a_first["id"]}
    assert account_a_followup["response"] == "updated account a answer"
    assert store.get(legacy["id"], account_id=None)["account_id"] is None
    assert store.get(legacy["id"], account_id="account-a") is None
    assert len(store.list(account_id="account-a")) == 1
    assert len(store.list(account_id="account-b")) == 1


def test_device_history_access_remains_unfiltered(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    account_entry = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "owned"}],
        response_content="owned",
        account_id="account-a",
    )
    unowned_entry = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "unowned"}],
        response_content="unowned",
    )

    assert {item["id"] for item in store.list(account_id=None)} == {
        account_entry["id"],
        unowned_entry["id"],
    }
    assert store.get(account_entry["id"], account_id=None) is not None
    assert store.delete(account_entry["id"], account_id=None) is True
    assert store.clear(account_id=None) == 1
    assert store.list(account_id=None) == []


def test_account_retention_does_not_remove_other_accounts_or_legacy_rows(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=1)
    unowned = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "unowned"}],
        response_content="preserve",
    )
    other_account = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "other account"}],
        response_content="preserve",
        account_id="account-b",
    )
    account_a_old = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account a old"}],
        response_content="replace",
        account_id="account-a",
    )
    account_a_new = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account a new"}],
        response_content="keep",
        account_id="account-a",
    )

    assert store.get(account_a_old["id"], account_id="account-a") is None
    assert store.get(account_a_new["id"], account_id="account-a") is not None
    assert store.get(other_account["id"], account_id="account-b") is not None
    assert store.get(unowned["id"], account_id=None) is not None


def test_history_store_keeps_distinct_conversations(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "db.sqlite"), limit=10)
    store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "话题 A"}],
        response_content="a",
    )
    store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "话题 B"}],
        response_content="b",
    )
    assert len(store.list()) == 2


def test_history_store_trims_to_limit(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=2)
    for index in range(4):
        store.add(
            model="answerly",
            request_messages=[{"role": "user", "content": f"m{index}"}],
            response_content=f"r{index}",
        )
    items = store.list()
    assert len(items) == 2
    assert [item["response"] for item in items] == ["r3", "r2"]


def test_history_endpoints_require_api_key(client: TestClient) -> None:
    assert client.get("/v1/history").status_code == 401
    assert client.delete("/v1/history").status_code == 401


def test_history_endpoints_roundtrip(client: TestClient) -> None:
    history.clear()
    account = accounts.find_by_key("test-api-key")
    entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "history please"}],
        response_content="recorded",
        source="manual",
        device_id="test-device",
        account_id=account.id,
    )

    listing = client.get("/v1/history", headers=headers()).json()
    assert listing["object"] == "list"
    assert [item["id"] for item in listing["data"]] == [entry["id"]]
    assert listing["data"][0]["messages"][0]["content"] == "history please"

    single = client.get(f"/v1/history/{entry['id']}", headers=headers())
    assert single.status_code == 200
    assert single.json()["response"] == "recorded"

    deleted = client.delete(f"/v1/history/{entry['id']}", headers=headers())
    assert deleted.status_code == 200
    assert client.get("/v1/history", headers=headers()).json()["data"] == []
    assert client.get(f"/v1/history/{entry['id']}", headers=headers()).status_code == 404


def test_history_clear_endpoint(client: TestClient) -> None:
    history.clear()
    account = accounts.find_by_key("test-api-key")
    history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "one"}],
        response_content="a",
        account_id=account.id,
    )
    history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "two"}],
        response_content="b",
        account_id=account.id,
    )
    response = client.delete("/v1/history", headers=headers())
    assert response.status_code == 200
    assert response.json()["removed"] == 2
    assert client.get("/v1/history", headers=headers()).json()["data"] == []
