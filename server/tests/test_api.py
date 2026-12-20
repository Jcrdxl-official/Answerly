import asyncio
import base64
import json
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
from app.tasks import DeviceOffline, TaskManager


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


def test_chat_without_device_fails_fast_without_auto_reply(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "test-device", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["type"] == "device_offline"


def test_streaming_without_device_fails_fast_without_auto_reply(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "test-device", "stream": True, "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["type"] == "device_offline"


def test_chat_without_device_uses_device_auto_reply(client: TestClient) -> None:
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        assert device.receive_json()["type"] == "task_available"
        device.send_json({"type": "auto_reply_config", "enabled": True, "content": "离线自动回复"})
        assert device.receive_json() == {"type": "auto_reply_configured", "enabled": True}
    response = client.post(
        "/v1/chat/completions",
        headers=headers(),
        json={"model": "test-device", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "离线自动回复"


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
        message = result["choices"][0]["message"]
        image = message["content"][1]
        assert image["type"] == "image_url"
        assert image["image_url"]["url"].startswith("data:image/png;base64,")
        assert message["images"] == [image]


def test_image_only_result_exposes_top_level_images_in_nonstream_and_stream(client: TestClient) -> None:
    main.history.clear(device_id="test-device")
    image = base64.b64encode(b"only-image").decode()
    expected = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}}
    for stream in (False, True):
        with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
            async def request() -> object:
                return await asyncio.to_thread(
                    lambda: client.post(
                        "/v1/chat/completions",
                        headers=headers(),
                        json={
                            "model": "test-device",
                            "stream": stream,
                            "messages": [{"role": "user", "content": "只发一张图"}],
                        },
                    )
                )

            async def answer() -> None:
                available = await asyncio.to_thread(device.receive_json)
                while not available["tasks"]:
                    available = await asyncio.to_thread(device.receive_json)
                task = available["tasks"][0]
                await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
                await asyncio.to_thread(device.receive_json)
                await asyncio.to_thread(device.send_json, {
                    "type": "task_result",
                    "task_id": task["task_id"],
                    "content": [{"type": "image", "mime_type": "image/jpeg", "data": image}],
                })

            async def run_both() -> tuple[object, None]:
                return await asyncio.gather(request(), answer())

            response, _ = asyncio.run(run_both())
            if not stream:
                message = response.json()["choices"][0]["message"]
                assert message["content"] == [expected]
                assert message["images"] == [expected]
            else:
                deltas = []
                for line in response.text.splitlines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    deltas.append(json.loads(line[6:])["choices"][0]["delta"])
                assert [delta for delta in deltas if "images" in delta] == [
                    {"content": [expected], "images": [expected]}
                ]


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
async def test_targeted_task_fails_fast_when_target_offline_without_auto_reply() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager()
    other = FakeWebSocket()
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
    with pytest.raises(DeviceOffline):
        await request
    assert other.messages[-1]["tasks"] == []

    await manager.configure_auto_reply("target-device", True, "target offline reply")
    result = await manager.dispatch(
        {
            "model": "target-device",
            "target_device_id": "target-device",
            "messages": [{"role": "user", "content": "wait for target"}],
        },
        1,
    )
    assert result["content"] == "target offline reply"


@pytest.mark.asyncio
async def test_offline_auto_reply_returns_without_device() -> None:
    manager = TaskManager()
    await manager.configure_auto_reply("device", True, "服务暂时离线，请稍后再试")
    result = await manager.dispatch(
        {"model": "answerly", "messages": [{"role": "user", "content": "Hi"}]},
        1,
    )
    assert result["content"] == "服务暂时离线，请稍后再试"


def test_history_endpoints_scope_api_keys_to_authorized_device_ids(
    client: TestClient,
) -> None:
    history = main.history
    history.clear(device_id="test-device")
    history.clear(device_id="other-device")
    accounts = main.accounts
    account_a = accounts.find_by_key("test-api-key")
    account_b, _ = accounts.create(
        name="shared-device-account",
        device_ids=["test-device"],
        api_key="other-api-key",
    )
    account_c, _ = accounts.create(
        name="other-device-account",
        device_ids=["other-device"],
        api_key="third-api-key",
    )
    account_a_headers = headers()
    account_b_headers = {"Authorization": "Bearer other-api-key"}
    account_c_headers = {"Authorization": "Bearer third-api-key"}
    device_key_headers = device_headers()

    shared_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "shared device entry"}],
        response_content="shared",
        device_id="test-device",
        account_id=account_a.id,
    )
    old_unowned_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "legacy unowned entry"}],
        response_content="legacy",
        device_id="test-device",
    )
    other_device_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "other device entry"}],
        response_content="other",
        device_id="other-device",
        account_id=account_c.id,
    )
    unassigned_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "no device id"}],
        response_content="unassigned",
        account_id=account_a.id,
    )

    account_a_listing = client.get(
        "/v1/history?device_id=test-device", headers=account_a_headers
    ).json()["data"]
    account_b_listing = client.get(
        "/v1/history?device_id=test-device", headers=account_b_headers
    ).json()["data"]
    assert {item["id"] for item in account_a_listing} == {
        shared_entry["id"],
        old_unowned_entry["id"],
    }
    assert {item["id"] for item in account_b_listing} == {
        shared_entry["id"],
        old_unowned_entry["id"],
    }
    assert client.get(
        "/v1/history?device_id=test-device", headers=account_c_headers
    ).status_code == 403
    assert client.get(
        "/v1/history?device_id=other-device", headers=account_a_headers
    ).status_code == 403
    assert client.get("/v1/history", headers=account_a_headers).status_code == 400
    assert {
        item["id"]
        for item in client.get(
            "/v1/history?device_id=other-device", headers=account_c_headers
        ).json()["data"]
    } == {other_device_entry["id"]}

    paged = client.get(
        "/v1/history?device_id=test-device&limit=1&offset=1",
        headers=account_a_headers,
    ).json()["data"]
    assert len(paged) == 1
    assert paged[0]["id"] == account_a_listing[1]["id"]

    assert client.get(
        f"/v1/history/{shared_entry['id']}?device_id=test-device",
        headers=account_b_headers,
    ).status_code == 200
    assert client.get(
        f"/v1/history/{other_device_entry['id']}?device_id=test-device",
        headers=account_a_headers,
    ).status_code == 404
    assert client.delete(
        f"/v1/history/{other_device_entry['id']}?device_id=test-device",
        headers=account_a_headers,
    ).status_code == 404
    assert client.get(
        f"/v1/history/{shared_entry['id']}",
        headers=device_key_headers,
    ).status_code == 200
    assert client.get(
        f"/v1/history/{other_device_entry['id']}",
        headers=device_key_headers,
    ).status_code == 404
    assert client.get(
        "/v1/history?device_id=other-device",
        headers=device_key_headers,
    ).status_code == 403

    deleted_shared = client.delete(
        f"/v1/history/{shared_entry['id']}?device_id=test-device",
        headers=account_b_headers,
    )
    assert deleted_shared.status_code == 200
    assert client.get(
        f"/v1/history/{shared_entry['id']}?device_id=test-device",
        headers=account_a_headers,
    ).status_code == 404
    cleared = client.delete(
        "/v1/history?device_id=test-device",
        headers=account_a_headers,
    )
    assert cleared.json()["removed"] == 1
    assert client.get(
        "/v1/history?device_id=test-device",
        headers=account_b_headers,
    ).json()["data"] == []
    assert history.get(
        other_device_entry["id"], device_id="other-device"
    ) is not None
    assert history.get(unassigned_entry["id"], device_id="test-device") is None

    device_clear = client.delete("/v1/history", headers=device_key_headers)
    assert device_clear.json()["removed"] == 0
    other_device_headers = {"X-Device-Key": "other-device-key"}
    other_listing = client.get("/v1/history", headers=other_device_headers).json()["data"]
    assert [item["id"] for item in other_listing] == [other_device_entry["id"]]
    device_clear_other = client.delete(
        "/v1/history", headers=other_device_headers
    )
    assert device_clear_other.json()["removed"] == 1
    assert history.get(other_device_entry["id"], device_id="other-device") is None


@pytest.mark.asyncio
async def test_history_change_notifications_are_scoped_to_device(tmp_path) -> None:
    history = HistoryStore(str(tmp_path / "history.db"), limit=10)
    first_entry = history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "first"}],
        response_content="first",
        device_id="test-device",
    )
    history.add(
        model="answerly",
        request_messages=[{"role": "user", "content": "second"}],
        response_content="second",
        device_id="other-device",
    )

    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

    manager = TaskManager(history)
    first = FakeWebSocket()
    second = FakeWebSocket()
    await manager.connect("test-device", first)
    await manager.connect("other-device", second)
    first.messages.clear()
    second.messages.clear()

    assert await manager.history_delete(
        first_entry["id"], device_id="test-device"
    )
    assert first.messages == [{"type": "history_deleted", "id": first_entry["id"]}]
    assert second.messages == []



def _with_long_task_timeout() -> object:
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        original = main.settings
        main.settings = replace(original, task_timeout_seconds=10.0)
        try:
            yield
        finally:
            main.settings = original

    return _ctx()


def test_models_declare_image_input_and_output_modalities(client: TestClient) -> None:
    models = client.get("/v1/models", headers=headers()).json()["data"]
    model = models[0]
    expected = ["text", "image"]
    assert model["capabilities"]["input_modalities"] == expected
    assert model["capabilities"]["output_modalities"] == expected
    assert model["input_modalities"] == expected
    assert model["output_modalities"] == expected
    assert model["architecture"]["modality"] == "text+image->text+image"
    assert model["architecture"]["input_modalities"] == expected
    assert model["architecture"]["output_modalities"] == expected


def test_inbound_multimodal_request_accepts_image_and_image_url(client: TestClient) -> None:
    main.history.clear(device_id="test-device")
    image = base64.b64encode(b"tiny-image-bytes").decode()
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "帮我看看这两张图"},
            {"type": "image", "mime_type": "image/png", "data": image},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
            {"type": "image_url", "image_url": f"data:image/webp;base64,{image}"},
        ],
    }]
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": messages},
                ).json()
            )

        async def answer() -> dict:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            await asyncio.to_thread(device.receive_json)
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": "看到了",
            })
            return task

        async def run_both() -> tuple[dict, dict]:
            return await asyncio.gather(request(), answer())

        result, received_task = asyncio.run(run_both())
    assert result["choices"][0]["message"]["content"] == "看到了"
    content = received_task["messages"][0]["content"]
    assert content[0]["text"] == "帮我看看这两张图"
    assert content[1]["type"] == "image"
    assert content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert content[3]["image_url"].startswith("data:image/webp;base64,")


@pytest.mark.parametrize(
    ("messages", "expected_status"),
    [
        (
            [{"role": "user", "content": [
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
            ]}],
            400,
        ),
        (
            [{"role": "user", "content": "earlier"}, {"role": "user", "content": [
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x").decode()},
            ]}],
            400,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode()},
            ]}],
            413,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x" * (6 * 1024 * 1024)).decode()},
                {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"x" * (6 * 1024 * 1024)).decode()},
            ]}],
            413,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image", "mime_type": "image/gif", "data": base64.b64encode(b"x").decode()},
            ]}],
            400,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image", "mime_type": "image/png", "data": "not@@base64!!"},
            ]}],
            400,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:text/plain;base64,eA=="}},
            ]}],
            400,
        ),
        (
            [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,@@@"}},
            ]}],
            400,
        ),
    ],
)
def test_inbound_invalid_or_oversized_images_are_rejected_without_broadcast(
    client: TestClient, messages: list[dict], expected_status: int
) -> None:
    main.history.clear(device_id="test-device")
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        assert device.receive_json() == {"type": "task_available", "tasks": []}
        response = client.post(
            "/v1/chat/completions",
            headers=headers(),
            json={"model": "test-device", "messages": messages},
        )
        assert response.status_code == expected_status
        detail = response.json()["detail"]
        assert "error" in detail
        assert detail["error"]["message"]
        assert main.manager._tasks == {}
        assert main.history.list(device_id="test-device") == []


def test_protocol_v2_task_available_is_lightweight_and_claim_returns_full_task(
    client: TestClient,
) -> None:
    image = base64.b64encode(b"v2-image-bytes").decode()
    image_data = f"data:image/png;base64,{image}"
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "请描述这张图片的内容"},
            {"type": "image_url", "image_url": {"url": image_data}},
        ],
    }]
    headers_v2 = {**device_headers(), "X-Answerly-Protocol": "2"}
    with client.websocket_connect("/ws/device?device_id=test-device", headers=headers_v2) as device:
        assert device.receive_json() == {"type": "task_available", "tasks": []}

        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": messages},
                ).json()
            )

        async def answer() -> None:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            assert "messages" not in task
            assert image not in json.dumps(task)
            assert task["preview"].startswith("user: 请描述这张图片的内容")
            assert "[图片]" in task["preview"]
            assert task["message_count"] == 1
            assert task["image_count"] == 1
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            claimed = await asyncio.to_thread(device.receive_json)
            assert claimed["type"] == "task_claimed"
            assert claimed["task"]["task_id"] == task["task_id"]
            assert claimed["task"]["messages"] == messages
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": "收到",
            })

        async def run_both() -> tuple[dict, None]:
            return await asyncio.gather(request(), answer())

        result, _ = asyncio.run(run_both())
        assert result["choices"][0]["message"]["content"] == "收到"


def test_legacy_protocol_keeps_full_task_available_and_plain_claim(client: TestClient) -> None:
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        assert device.receive_json() == {"type": "task_available", "tasks": []}

        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": [{"role": "user", "content": " legacy "}]},
                ).json()
            )

        async def answer() -> None:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            assert task["messages"] == [{"role": "user", "content": " legacy "}]
            assert "preview" not in task
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            claimed = await asyncio.to_thread(device.receive_json)
            assert claimed["type"] == "task_claimed"
            assert "task" not in claimed
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": "legacy answer",
            })

        async def run_both() -> tuple[dict, None]:
            return await asyncio.gather(request(), answer())

        result, _ = asyncio.run(run_both())
        assert result["choices"][0]["message"]["content"] == "legacy answer"


def test_mixed_text_and_multiple_images_result_preserved_in_nonstream_and_stream(
    client: TestClient,
) -> None:
    main.history.clear(device_id="test-device")
    image_a = base64.b64encode(b"first-image").decode()
    image_b = base64.b64encode(b"second-image").decode()
    mixed_content = [
        {"type": "text", "text": "说明文字"},
        {"type": "image", "mime_type": "image/png", "data": image_a},
        {"type": "image", "mime_type": "image/jpeg", "data": image_b},
    ]
    for stream in (False, True):
        with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
            async def request() -> object:
                return await asyncio.to_thread(
                    lambda: client.post(
                        "/v1/chat/completions",
                        headers=headers(),
                        json={
                            "model": "test-device",
                            "stream": stream,
                            "messages": [{"role": "user", "content": "回复文字加两张图"}],
                        },
                    )
                )

            async def answer() -> None:
                available = await asyncio.to_thread(device.receive_json)
                while not available["tasks"]:
                    available = await asyncio.to_thread(device.receive_json)
                task = available["tasks"][0]
                await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
                await asyncio.to_thread(device.receive_json)
                await asyncio.to_thread(device.send_json, {
                    "type": "task_result",
                    "task_id": task["task_id"],
                    "content": mixed_content,
                })

            async def run_both() -> tuple[object, None]:
                return await asyncio.gather(request(), answer())

            response, _ = asyncio.run(run_both())
            if not stream:
                message = response.json()["choices"][0]["message"]
                content = message["content"]
                images = message["images"]
                stream_deltas = []
            else:
                content = None
                images = []
                stream_deltas = []
                for line in response.text.splitlines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    chunk = json.loads(line[6:])
                    delta = chunk["choices"][0]["delta"]
                    if content is None and "content" in delta:
                        content = delta["content"]
                    images.extend(delta.get("images", []))
                    stream_deltas.append(delta)
                assert content is not None
            assert content[0] == {"type": "text", "text": "说明文字"}
            assert content[1]["type"] == "image_url"
            assert content[1]["image_url"]["url"] == f"data:image/png;base64,{image_a}"
            assert content[2]["type"] == "image_url"
            assert content[2]["image_url"]["url"] == f"data:image/jpeg;base64,{image_b}"
            assert images == content[1:]
            if stream:
                assert [delta for delta in stream_deltas if "images" in delta] == [
                    {"content": content, "images": [content[1]]},
                    {"content": "\n", "images": [content[2]]},
                ]

        entries = main.history.list(device_id="test-device")
        assert len(entries) == 1
        assert entries[0]["response"] == mixed_content


def test_invalid_task_result_is_rejected_and_device_receives_task_rejected(
    client: TestClient,
) -> None:
    main.history.clear(device_id="test-device")
    with _with_long_task_timeout():
        _run_invalid_task_result_rejection_test(client)


def _run_invalid_task_result_rejection_test(client: TestClient) -> None:
    oversized_total = [
        {"type": "text", "text": "超大回复"},
        {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"a" * (5 * 1024 * 1024)).decode()},
        {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"b" * (5 * 1024 * 1024 + 1)).decode()},
    ]
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        async def request() -> int:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": [{"role": "user", "content": "给结果"}]},
                ).status_code
            )

        async def answer() -> dict:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            await asyncio.to_thread(device.receive_json)
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": oversized_total,
            })
            return await asyncio.to_thread(device.receive_json)

        async def run_both() -> tuple[int, dict]:
            return await asyncio.gather(request(), answer())

        status_code, rejection = asyncio.run(run_both())
    assert status_code == 502
    assert rejection["type"] == "task_rejected"
    assert rejection["task_id"]
    assert rejection["reason"] == "invalid_result"
    assert "10 MB" in rejection["message"]
    assert main.history.list(device_id="test-device") == []


def test_too_many_images_task_result_is_rejected_with_identifiable_error(
    client: TestClient,
) -> None:
    image = base64.b64encode(b"img").decode()
    content = [{"type": "image", "mime_type": "image/png", "data": image} for _ in range(6)]
    with client.websocket_connect("/ws/device?device_id=test-device", headers=device_headers()) as device:
        async def request() -> dict:
            return await asyncio.to_thread(
                lambda: client.post(
                    "/v1/chat/completions",
                    headers=headers(),
                    json={"model": "test-device", "messages": [{"role": "user", "content": "太多图"}]},
                ).json()
            )

        async def answer() -> dict:
            available = await asyncio.to_thread(device.receive_json)
            while not available["tasks"]:
                available = await asyncio.to_thread(device.receive_json)
            task = available["tasks"][0]
            await asyncio.to_thread(device.send_json, {"type": "task_claim", "task_id": task["task_id"]})
            await asyncio.to_thread(device.receive_json)
            await asyncio.to_thread(device.send_json, {
                "type": "task_result",
                "task_id": task["task_id"],
                "content": content,
            })
            return await asyncio.to_thread(device.receive_json)

        async def run_both() -> tuple[dict, dict]:
            return await asyncio.gather(request(), answer())

        result, rejection = asyncio.run(run_both())
    assert result["detail"]["error"]["type"] == "invalid_result"
    assert result["detail"]["error"]["code"] == "invalid_task_result"
    assert rejection["type"] == "task_rejected"
    assert rejection["reason"] == "invalid_result"
    assert "5 images" in rejection["message"]
