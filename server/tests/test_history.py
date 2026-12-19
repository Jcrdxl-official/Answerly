import json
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
    legacy_account = accounts.find_by_key("test-api-key")
    assert legacy_account is not None
    if "test-device" not in legacy_account.device_ids:
        accounts.update(
            legacy_account.id,
            name=legacy_account.name,
            device_ids=[*legacy_account.device_ids, "test-device"],
            enabled=True,
        )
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
        device_id="test-device",
    )
    items = store.list(device_id="test-device")
    assert [item["id"] for item in items] == [second["id"], first["id"]]
    assert store.get(first["id"], device_id="test-device")["response"] == "hello"
    assert store.delete(first["id"], device_id="test-device") is True
    assert store.get(first["id"], device_id="test-device") is None
    assert store.clear(device_id="test-device") == 1
    assert store.list(device_id="test-device") == []


def test_history_store_merges_same_conversation(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    first = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "你好哦"}],
        response_content="不哥们",
        device_id="test-device",
        account_id="account-a",
    )
    second = store.add(
        model="answerly",
        request_messages=[
            {"role": "user", "content": "你好哦"},
            {"role": "assistant", "content": "不哥们"},
            {"role": "user", "content": "商丘"},
        ],
        response_content="ee",
        device_id="test-device",
        account_id="account-a",
    )
    items = store.list(device_id="test-device")
    assert len(items) == 1
    assert second["id"] == first["id"]
    assert items[0]["response"] == "ee"
    assert len(items[0]["messages"]) == 3
    assert items[0]["updated_at"] >= items[0]["created_at"]


def test_history_store_shares_history_by_device_across_accounts(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    messages = [{"role": "user", "content": "same topic"}]
    legacy = store.add(
        model="answerly",
        request_messages=messages,
        response_content="legacy response",
        device_id="android-1",
    )
    with sqlite3.connect(str(tmp_path / "history.db")) as connection:
        connection.execute(
            "UPDATE chat_history SET conversation_key = ? WHERE id = ?",
            (f"legacy:{conversation_key(messages)}", legacy["id"]),
        )

    account_a = store.add(
        model="answerly",
        request_messages=messages,
        response_content="account a response",
        device_id="android-1",
        account_id="account-a",
    )
    account_b_followup = store.add(
        model="answerly",
        request_messages=messages + [
            {"role": "assistant", "content": "account a response"},
            {"role": "user", "content": "follow-up"},
        ],
        response_content="account b response",
        device_id="android-1",
        account_id="account-b",
    )
    other_device = store.add(
        model="answerly",
        request_messages=messages,
        response_content="other device response",
        device_id="QQ",
        account_id="account-c",
    )

    assert account_a["id"] == legacy["id"]
    assert account_b_followup["id"] == legacy["id"]
    assert account_b_followup["response"] == "account b response"
    assert [item["id"] for item in store.list(device_id="android-1")] == [legacy["id"]]
    assert store.get(legacy["id"], device_id="QQ") is None
    assert store.delete(legacy["id"], device_id="QQ") is False
    assert [item["id"] for item in store.list(device_id="QQ")] == [other_device["id"]]
    assert store.clear(device_id="android-1") == 1
    assert store.get(other_device["id"], device_id="QQ") is not None


def test_history_store_leaves_records_without_device_id_unscoped(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=10)
    unassigned = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "unassigned"}],
        response_content="legacy",
        account_id="account-a",
        device_id=None,
    )
    assigned = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "assigned"}],
        response_content="device",
        device_id="android-1",
    )

    assert store.list(device_id="android-1") == [assigned]
    assert store.get(unassigned["id"], device_id="android-1") is None
    assert store.delete(unassigned["id"], device_id="android-1") is False
    assert store.clear(device_id="android-1") == 1
    with sqlite3.connect(str(tmp_path / "history.db")) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM chat_history WHERE id = ? AND device_id IS NULL",
            (unassigned["id"],),
        ).fetchone()[0] == 1


def test_history_store_retention_is_per_device(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=1)
    device_a_old = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "device a old"}],
        response_content="replace",
        device_id="android-1",
    )
    device_b = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "device b"}],
        response_content="preserve",
        device_id="QQ",
    )
    device_a_new = store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "device a new"}],
        response_content="keep",
        device_id="android-1",
    )

    assert store.get(device_a_old["id"], device_id="android-1") is None
    assert store.get(device_a_new["id"], device_id="android-1") is not None
    assert store.get(device_b["id"], device_id="QQ") is not None


def test_history_store_keeps_distinct_conversations(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "db.sqlite"), limit=10)
    store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "话题 A"}],
        response_content="a",
        device_id="test-device",
    )
    store.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "话题 B"}],
        response_content="b",
        device_id="test-device",
    )
    assert len(store.list(device_id="test-device")) == 2


def test_history_store_trims_to_limit(tmp_path) -> None:
    store = HistoryStore(str(tmp_path / "history.db"), limit=2)
    for index in range(4):
        store.add(
            model="answerly",
            request_messages=[{"role": "user", "content": f"m{index}"}],
            response_content=f"r{index}",
            device_id="test-device",
        )
    items = store.list(device_id="test-device")
    assert len(items) == 2
    assert [item["response"] for item in items] == ["r3", "r2"]


def test_history_endpoints_require_api_key(client: TestClient) -> None:
    assert client.get("/v1/history?device_id=test-device").status_code == 401
    assert client.delete("/v1/history?device_id=test-device").status_code == 401


def test_history_endpoints_roundtrip(client: TestClient) -> None:
    history.clear(device_id="test-device")
    account = accounts.find_by_key("test-api-key")
    entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "history please"}],
        response_content="recorded",
        source="manual",
        device_id="test-device",
        account_id=account.id,
    )

    listing = client.get(
        "/v1/history?device_id=test-device", headers=headers()
    ).json()
    assert listing["object"] == "list"
    assert [item["id"] for item in listing["data"]] == [entry["id"]]
    assert listing["data"][0]["messages"][0]["content"] == "history please"

    single = client.get(
        f"/v1/history/{entry['id']}?device_id=test-device",
        headers=headers(),
    )
    assert single.status_code == 200
    assert single.json()["response"] == "recorded"

    deleted = client.delete(
        f"/v1/history/{entry['id']}?device_id=test-device",
        headers=headers(),
    )
    assert deleted.status_code == 200
    assert client.get(
        "/v1/history?device_id=test-device", headers=headers()
    ).json()["data"] == []
    assert client.get(
        f"/v1/history/{entry['id']}?device_id=test-device",
        headers=headers(),
    ).status_code == 404


def test_history_clear_endpoint(client: TestClient) -> None:
    history.clear(device_id="test-device")
    account = accounts.find_by_key("test-api-key")
    history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "one"}],
        response_content="a",
        device_id="test-device",
        account_id=account.id,
    )
    history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "two"}],
        response_content="b",
        device_id="test-device",
        account_id=account.id,
    )
    response = client.delete(
        "/v1/history?device_id=test-device", headers=headers()
    )
    assert response.status_code == 200
    assert response.json()["removed"] == 2
    assert client.get(
        "/v1/history?device_id=test-device", headers=headers()
    ).json()["data"] == []


def test_history_summary_endpoint_strips_image_payload_but_detail_is_full(
    client: TestClient,
) -> None:
    history.clear(device_id="test-device")
    account = accounts.find_by_key("test-api-key")
    image = "c2VjcmV0LWltYWdlLWJ5dGVz"
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "这是什么"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
            {"type": "image", "mime_type": "image/jpeg", "data": image},
        ],
    }]
    response_content = [
        {"type": "text", "text": "回答"},
        {"type": "image", "mime_type": "image/webp", "data": image},
    ]
    entry = history.add(
        model="answerly",
        request_messages=messages,
        response_content=response_content,
        device_id="test-device",
        account_id=account.id,
    )

    for flag in ("1", "true"):
        listing = client.get(
            f"/v1/history?device_id=test-device&summary={flag}", headers=headers()
        ).json()
        item = listing["data"][0]
        assert item["id"] == entry["id"]
        serialized = json.dumps(item, ensure_ascii=False)
        assert image not in serialized
        assert "base64," in serialized or "[图片]" in serialized
        assert item["summary"] is True
        user_content = item["messages"][0]["content"]
        assert user_content[0] == {"type": "text", "text": "这是什么"}
        assert user_content[1]["type"] == "image_url"
        assert user_content[1]["omitted"] is True
        assert user_content[1]["image_url"]["url"] == "data:image/png;base64,"
        assert user_content[2] == {"type": "image", "omitted": True, "mime_type": "image/jpeg"}
        assert item["response"][0] == {"type": "text", "text": "回答"}
        assert item["response"][1] == {"type": "image", "omitted": True, "mime_type": "image/webp"}

    without_summary = client.get(
        "/v1/history?device_id=test-device", headers=headers()
    ).json()["data"][0]
    assert image in json.dumps(without_summary, ensure_ascii=False)
    detail = client.get(
        f"/v1/history/{entry['id']}?device_id=test-device", headers=headers()
    ).json()
    assert detail["messages"] == messages
    assert detail["response"] == response_content
