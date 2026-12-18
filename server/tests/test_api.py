import asyncio
import base64
from dataclasses import replace
import os

os.environ.setdefault("RELAY_API_KEYS", "test-api-key")
os.environ.setdefault("RELAY_DEVICE_KEYS", "test-device:test-device-key")
os.environ.setdefault("RELAY_TASK_TIMEOUT_SECONDS", "0.05")

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main
from app.accounts import AccountStore
from app.devices import DeviceStore
from app.history import HistoryStore
from app.tasks import TaskManager


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    db_path = str(tmp_path / "answerly.db")
    history_store = HistoryStore(db_path, limit=20)
    device_store = DeviceStore(db_path)
    device_store.import_legacy({
        "test-device": "test-device-key",
        "other-device": "other-device-key",
    })
    account_store = AccountStore(db_path)
    account_store.create(
        name="test-account",
        device_ids=["test-device"],
        api_key="test-api-key",
    )
    manager = TaskManager(history_store)
    monkeypatch.setattr(main, "history", history_store)
    monkeypatch.setattr(main, "devices", device_store)
    monkeypatch.setattr(main, "accounts", account_store)
    monkeypatch.setattr(main, "manager", manager)
    monkeypatch.setattr(
        main,
        "settings",
        replace(main.settings, task_timeout_seconds=0.05),
    )
    with TestClient(main.app) as test_client:
        yield test_client


def headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-api-key"}


def device_headers(device_key: str = "test-device-key") -> dict[str, str]:
    return {"X-Device-Key": device_key}


def admin_login(client: TestClient) -> None:
    response = client.post(
        "/admin/api/login",
        json={
            "username": main.settings.admin_username,
            "password": main.settings.admin_password,
        },
    )
    assert response.status_code == 200


def test_models_requires_auth(client: TestClient) -> None:
    assert client.get("/v1/models").status_code == 401
    models = client.get("/v1/models", headers=headers()).json()["data"]
    assert [model["id"] for model in models] == ["test-device"]
    assert models[0]["capabilities"]["output_modalities"] == ["text", "image"]


def test_model_access_is_scoped_to_api_key(client: TestClient) -> None:
    from app.main import accounts

    accounts.create(
        name="other-account",
        device_ids=["other-device"],
        api_key="other-api-key",
    )
    response = client.get(
        "/v1/models",
        headers={"Authorization": "Bearer other-api-key"},
    )
    assert [model["id"] for model in response.json()["data"]] == ["other-device"]
    denied = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "other-device", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert denied.status_code == 400


def test_admin_can_create_api_key_with_multiple_device_models(client: TestClient) -> None:
    admin_login(client)
    created = client.post(
        "/admin/api/accounts",
        json={"name": "multi-model", "device_ids": ["test-device", "other-device"]},
    )
    assert created.status_code == 200
    api_key = created.json()["api_key"]

    response = client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert [model["id"] for model in response.json()["data"]] == [
        "other-device",
        "test-device",
    ]


def test_admin_device_key_is_one_time_and_rotation_revokes_old_key(
    client: TestClient,
) -> None:
    admin_login(client)
    created = client.post("/admin/api/devices", json={"device_id": "new-device"})
    assert created.status_code == 200
    first_key = created.json()["device_key"]
    assert first_key.startswith("dk-")

    listed = client.get("/admin/api/devices").json()["data"]
    assert all("device_key" not in device for device in listed)

    replacement = client.post("/admin/api/devices/new-device/regenerate-key")
    assert replacement.status_code == 200
    new_key = replacement.json()["device_key"]
    assert new_key != first_key

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws/device?device_id=new-device",
            headers=device_headers(first_key),
        ):
            pass
    with client.websocket_connect(
        "/ws/device?device_id=new-device",
        headers=device_headers(new_key),
    ) as device:
        assert device.receive_json() == {"type": "task_available", "tasks": []}


def test_chat_without_device_waits_until_timeout(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "test-device", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 504


def test_streaming_without_device_waits_until_timeout(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "test-device", "stream": True, "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 504


def test_device_websocket_authentication_uses_apk_header(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws/device?device_id=test-device",
            headers=device_headers("wrong-key"),
        ):
            pass
    with client.websocket_connect(
        "/ws/device?device_id=test-device",
        headers=device_headers(),
    ) as device:
        assert device.receive_json() == {"type": "task_available", "tasks": []}


def test_end_to_end_manual_answer(client: TestClient) -> None:
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": [{"role": "user", "content": "Hi"}]},
                ).json()
            )

        async def answer() -> None:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            claimed = await asyncio.to_thread(device.receive_json)
            assert claimed["type"] == "task_claimed"
            await asyncio.to_thread(device.send_json, {"type": "task_result", "task_id": task["task_id"], "content": "Hello"})

        async def run_both() -> tuple[dict, None]:
            return await asyncio.gather(request(), answer())

        result, _ = asyncio.run(run_both())
        assert result["choices"][0]["message"]["content"] == "Hello"


def test_end_to_end_image_answer(client: TestClient) -> None:
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": [{"role": "user", "content": "send an image"}]},
                ).json()
            )

        async def answer() -> None:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            await asyncio.to_thread(device.receive_json)
            image = base64.b64encode(b"fake-png").decode()
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": [
                    {"type": "text", "text": "see image"},
                    {"type": "image", "mime_type": "image/png", "data": image},
                ],
            })

        async def run_both() -> tuple[dict, None]:
            return await asyncio.gather(request(), answer())

        result, _ = asyncio.run(run_both())
        image = result["choices"][0]["message"]["content"][1]
        assert image["type"] == "image_url"
        assert image["image_url"]["url"].startswith("data:image/png;base64,")


def test_task_timeout(client: TestClient) -> None:
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()):
        response = client.post(
            "/v1/chat/completions",
            headers=headers(),
            json={"model": "test-device", "messages": [{"role": "user", "content": "Hi"}]},
        )
        assert response.status_code == 504


@pytest.mark.asyncio
async def test_tasks_can_be_claimed_in_any_order() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager()
    device = FakeWebSocket()
    await manager.connect("device", device)
    first = asyncio.create_task(manager.dispatch({"model": "answerly", "messages": [{"content": "first"}]}, 1))
    second = asyncio.create_task(manager.dispatch({"model": "answerly", "messages": [{"content": "second"}]}, 1))
    await asyncio.sleep(0)

    available = device.messages[-1]["tasks"]
    assert len(available) == 2
    second_id = available[1]["task_id"]
    first_id = available[0]["task_id"]
    assert await manager.claim("device", device, second_id) == "claimed"
    await manager.resolve("device", device, second_id, {"task_id": second_id, "content": "second answer"})
    await asyncio.sleep(0)
    assert await manager.claim("device", device, first_id) == "claimed"
    await manager.resolve("device", device, first_id, {"task_id": first_id, "content": "first answer"})

    results = await asyncio.gather(first, second)
    assert {result["content"] for result in results} == {"first answer", "second answer"}


@pytest.mark.asyncio
async def test_task_waits_for_device_that_connects_later() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager()
    request = asyncio.create_task(
        manager.dispatch(
            {"model": "answerly", "messages": [{"role": "user", "content": "later"}]},
            1,
        )
    )
    await asyncio.sleep(0)
    device = FakeWebSocket()
    await manager.connect("device", device)
    task = device.messages[-1]["tasks"][0]
    assert await manager.claim("device", device, task["task_id"]) == "claimed"
    await manager.resolve("device", device, task["task_id"], {"task_id": task["task_id"], "content": "answer"})
    assert (await request)["content"] == "answer"


@pytest.mark.asyncio
async def test_targeted_tasks_are_only_sent_to_and_claimed_by_target() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager()
    target = FakeWebSocket()
    other = FakeWebSocket()
    await manager.connect("target-device", target)
    await manager.connect("other-device", other)
    request = asyncio.create_task(
        manager.dispatch(
            {
                "model": "target-device",
                "target_device_id": "target-device",
                "messages": [{"role": "user", "content": "route me"}],
            },
            1,
        )
    )
    await asyncio.sleep(0)

    target_tasks = target.messages[-1]["tasks"]
    assert len(target_tasks) == 1
    task_id = target_tasks[0]["task_id"]
    assert other.messages[-1]["tasks"] == []
    assert await manager.claim("other-device", other, task_id) == "wrong_device"
    assert await manager.claim("target-device", target, task_id) == "claimed"
    await manager.resolve("target-device", target, task_id, {"content": "routed"})
    assert (await request)["content"] == "routed"


@pytest.mark.asyncio
async def test_targeted_task_waits_for_target_instead_of_using_another_device() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager()
    other = FakeWebSocket()
    target = FakeWebSocket()
    await manager.connect("other-device", other)
    request = asyncio.create_task(
        manager.dispatch(
            {
                "model": "target-device",
                "target_device_id": "target-device",
                "messages": [{"role": "user", "content": "wait for target"}],
            },
            1,
        )
    )
    await asyncio.sleep(0)
    assert other.messages[-1]["tasks"] == []
    assert not request.done()

    await manager.connect("target-device", target)
    task = target.messages[-1]["tasks"][0]
    assert await manager.claim("target-device", target, task["task_id"]) == "claimed"
    await manager.resolve("target-device", target, task["task_id"], {"content": "target answer"})
    assert (await request)["content"] == "target answer"


@pytest.mark.asyncio
async def test_offline_auto_reply_returns_without_device() -> None:
    manager = TaskManager()
    await manager.configure_auto_reply("device", True, "服务暂时离线，请稍后再试")
    result = await manager.dispatch(
        {"model": "answerly", "messages": [{"role": "user", "content": "Hi"}]},
        1,
    )
    assert result["content"] == "服务暂时离线，请稍后再试"


def test_history_endpoints_isolate_api_accounts_and_preserve_device_view(
    client: TestClient,
) -> None:
    history = main.history
    history.clear()
    accounts = main.accounts
    account_a = accounts.find_by_key("test-api-key")
    account_b, _ = accounts.create(
        name="other-account",
        device_ids=["other-device"],
        api_key="other-api-key",
    )
    account_a_headers = headers()
    account_b_headers = {"Authorization": "Bearer other-api-key"}
    device_key_headers = device_headers()

    account_a_entries = [
        history.add(
            model="answerly",
            request_messages=[{"role": "user", "content": f"account a {index}"}],
            response_content=f"a{index}",
            account_id=account_a.id,
        )
        for index in range(2)
    ]
    account_b_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "account b"}],
        response_content="b",
        account_id=account_b.id,
    )
    unowned_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "unowned"}],
        response_content="legacy",
    )

    account_a_listing = client.get("/v1/history", headers=account_a_headers).json()["data"]
    account_b_listing = client.get("/v1/history", headers=account_b_headers).json()["data"]
    assert {item["id"] for item in account_a_listing} == {
        item["id"] for item in account_a_entries
    }
    assert {item["id"] for item in account_b_listing} == {account_b_entry["id"]}
    paged = client.get(
        "/v1/history?limit=1&offset=1",
        headers=account_a_headers,
    ).json()["data"]
    assert len(paged) == 1
    assert paged[0]["id"] == account_a_listing[1]["id"]

    protected_entries = [
        (account_a_headers, account_b_entry),
        *((account_b_headers, entry) for entry in account_a_entries),
        (account_a_headers, unowned_entry),
        (account_b_headers, unowned_entry),
    ]
    for api_headers, protected_entry in protected_entries:
        assert client.get(
            f"/v1/history/{protected_entry['id']}",
            headers=api_headers,
        ).status_code == 404
        assert client.delete(
            f"/v1/history/{protected_entry['id']}",
            headers=api_headers,
        ).status_code == 404

    cleared_b = client.delete("/v1/history", headers=account_b_headers)
    assert cleared_b.json()["removed"] == 1
    assert all(
        history.get(entry["id"], account_id=account_a.id) is not None
        for entry in account_a_entries
    )
    assert history.get(unowned_entry["id"], account_id=None) is not None

    cleared_a = client.delete("/v1/history", headers=account_a_headers)
    assert cleared_a.json()["removed"] == 2
    assert history.get(unowned_entry["id"], account_id=None) is not None

    device_listing = client.get("/v1/history", headers=device_key_headers).json()["data"]
    assert {item["id"] for item in device_listing} == {unowned_entry["id"]}
    device_clear = client.delete("/v1/history", headers=device_key_headers)
    assert device_clear.json()["removed"] == 1
    assert history.list() == []
