from __future__ import annotations

import json
import secrets
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from .accounts import Account, AccountStore
from .config import Settings
from .history import HistoryStore
from .tasks import AllDevicesDisconnected, NoDeviceConnected, TaskError, TaskManager, TaskTimedOut

settings = Settings.from_env()
history = HistoryStore(settings.history_db_path, settings.history_limit)
accounts = AccountStore(settings.history_db_path)
accounts.ensure_legacy_accounts(settings.api_keys, settings.model_id)
manager = TaskManager(history)
app = FastAPI(title="Answerly API", version="0.1.0")
_admin_sessions: dict[str, float] = {}


class ChatRequest(BaseModel):
    model: str = "answerly"
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    metadata: dict[str, Any] | None = None


class AdminLoginRequest(BaseModel):
    username: str
    password: str


class AccountRequest(BaseModel):
    name: str
    model_name: str
    enabled: bool = True
    device_id: str | None = None


def _token(authorization: str | None, x_api_key: str | None) -> str | None:
    if x_api_key:
        return x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def _account_for_request(authorization: str | None, x_api_key: str | None) -> Account:
    account = accounts.find_by_key(_token(authorization, x_api_key) or "")
    if account is None or not account.enabled:
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid API key", "type": "authentication_error"}})
    return account


def _require_history_access(
    authorization: str | None,
    x_api_key: str | None,
    x_device_key: str | None,
) -> Account | None:
    account = accounts.find_by_key(_token(authorization, x_api_key) or "")
    if account is not None and account.enabled:
        return account
    if x_device_key and x_device_key in settings.device_keys.values():
        return None
    raise HTTPException(status_code=401, detail={"error": {"message": "invalid API key", "type": "authentication_error"}})


def _admin_session_valid(token: str | None) -> bool:
    if not token:
        return False
    expires = _admin_sessions.get(token)
    if expires is None:
        return False
    if expires <= time.time():
        _admin_sessions.pop(token, None)
        return False
    return True


def _require_admin(request: Request) -> None:
    if not _admin_session_valid(request.cookies.get("answerly_admin")):
        raise HTTPException(status_code=401, detail="administrator authentication required")


def _account_json(account: Account, api_key: str | None = None) -> dict[str, Any]:
    result = {
        "id": account.id,
        "name": account.name,
        "model_name": account.model_name,
        "enabled": account.enabled,
        "device_id": account.device_id,
        "key_prefix": account.key_prefix,
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }
    if api_key is not None:
        result["api_key"] = api_key
    return result


def _require_device_key(websocket: WebSocket, device_id: str) -> bool:
    provided = websocket.headers.get("x-device-key") or _token(websocket.headers.get("authorization"), None)
    return device_id in settings.device_ids and provided == settings.device_keys.get(device_id)


def _openai_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    normalized = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            normalized.append(item)
            continue
        mime_type = item.get("mime_type", "image/jpeg")
        normalized.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{item['data']}"},
        })
    return normalized


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/models")
async def models(authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    account = _account_for_request(authorization, x_api_key)
    return {
        "object": "list",
        "data": [{
            "id": account.model_name,
            "object": "model",
            "created": 0,
            "owned_by": "answerly",
            "capabilities": {
                "input_modalities": ["text", "image"],
                "output_modalities": ["text", "image"],
            },
        }],
    }


@app.post("/v1/chat/completions", response_model=None)
async def chat_completions(
    request: ChatRequest,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> dict[str, Any] | StreamingResponse:
    account = _account_for_request(authorization, x_api_key)
    if request.model != account.model_name:
        raise HTTPException(status_code=400, detail={"error": {"message": f"model must be {account.model_name}", "type": "invalid_request_error"}})
    try:
        payload = request.model_dump()
        payload.update({"account_id": account.id, "account_name": account.name})
        result = await manager.dispatch(payload, settings.task_timeout_seconds)
    except NoDeviceConnected as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": str(exc), "type": "device_unavailable"}}) from exc
    except AllDevicesDisconnected as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": str(exc), "type": "device_disconnected"}}) from exc
    except TaskTimedOut as exc:
        raise HTTPException(status_code=504, detail={"error": {"message": str(exc), "type": "timeout"}}) from exc
    except TaskError as exc:
        raise HTTPException(status_code=502, detail={"error": {"message": str(exc), "type": "device_error"}}) from exc

    response = {
        "id": f"chatcmpl-{result['task_id']}",
        "object": "chat.completion",
        "created": result.get("created", 0),
        "model": request.model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": _openai_content(result["content"])},
            "finish_reason": result.get("finish_reason", "stop"),
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    if not request.stream:
        return response

    chunk_id = response["id"]
    created = response["created"]
    content = _openai_content(result["content"])

    def event_stream():
        role_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": request.model,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        content_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": request.model,
            "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
        }
        final_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": request.model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": response["choices"][0]["finish_reason"]}],
        }
        for chunk in (role_chunk, content_chunk, final_chunk):
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/v1/history")
async def history_list(
    limit: int = 100,
    offset: int = 0,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    account = _require_history_access(authorization, x_api_key, x_device_key)
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    items = manager.history_list(
        limit=limit,
        offset=offset,
        account_id=account.id if account is not None else None,
    )
    return {"object": "list", "data": items}


@app.get("/v1/history/{entry_id}")
async def history_get(
    entry_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    account = _require_history_access(authorization, x_api_key, x_device_key)
    entry = manager.history_get(entry_id, account_id=account.id if account is not None else None)
    if entry is None:
        raise HTTPException(status_code=404, detail={"error": {"message": "history entry not found", "type": "not_found"}})
    return entry


@app.delete("/v1/history/{entry_id}")
async def history_delete(
    entry_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    account = _require_history_access(authorization, x_api_key, x_device_key)
    deleted = await manager.history_delete(
        entry_id,
        account_id=account.id if account is not None else None,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail={"error": {"message": "history entry not found", "type": "not_found"}})
    return {"deleted": True, "id": entry_id}


@app.delete("/v1/history")
async def history_clear(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    account = _require_history_access(authorization, x_api_key, x_device_key)
    removed = await manager.history_clear(
        account_id=account.id if account is not None else None
    )
    return {"deleted": True, "removed": removed}


ADMIN_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Answerly accounts</title>
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;background:#f6f7f9;color:#202124}
main{background:white;border-radius:12px;padding:1.5rem;box-shadow:0 2px 12px #0001}
input,button{font:inherit;padding:.55rem .7rem;margin:.25rem 0} input{width:100%;box-sizing:border-box}
button{cursor:pointer;border:1px solid #bbb;border-radius:6px;background:#fff} button.primary{background:#1769e0;color:#fff;border-color:#1769e0}
table{width:100%;border-collapse:collapse;margin-top:1rem} th,td{text-align:left;padding:.65rem;border-bottom:1px solid #eee;vertical-align:top}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:.6rem}.error{color:#b00020}.key{background:#fff7d6;padding:.7rem;word-break:break-all}
.muted{color:#666;font-size:.9rem}.hidden{display:none}
</style>
</head>
<body><main>
<h1>Answerly accounts</h1>
<section id="login">
<p class="muted">Administrator login</p>
<input id="username" placeholder="Username" autocomplete="username">
<input id="password" type="password" placeholder="Password" autocomplete="current-password">
<button class="primary" onclick="login()">Sign in</button><p id="loginError" class="error"></p>
</section>
<section id="app" class="hidden">
<button onclick="logout()">Sign out</button>
<h2>Create account</h2>
<div class="grid">
<input id="name" placeholder="Account name">
<input id="model" placeholder="Model name">
<input id="device" placeholder="Device ID (optional)">
</div>
<button class="primary" onclick="createAccount()">Create account</button>
<p id="message" class="key hidden"></p>
<h2>Accounts</h2><table><thead><tr><th>Name</th><th>Model</th><th>Key</th><th>Status</th><th>Actions</th></tr></thead><tbody id="rows"></tbody></table>
</section>
<script>
const $=id=>document.getElementById(id);
async function api(url, options={}){const r=await fetch(url,{credentials:'same-origin',headers:{'Content-Type':'application/json',...(options.headers||{})},...options});if(r.status===401)showLogin();const data=await r.json().catch(()=>({}));if(!r.ok)throw new Error(data.detail||data.error||'Request failed');return data}
function showLogin(){$('login').classList.remove('hidden');$('app').classList.add('hidden')}
function showApp(){$('login').classList.add('hidden');$('app').classList.remove('hidden');load()}
async function login(){try{await api('/admin/api/login',{method:'POST',body:JSON.stringify({username:$('username').value,password:$('password').value})});showApp()}catch(e){$('loginError').textContent=e.message}}
async function logout(){await api('/admin/api/logout',{method:'POST'});showLogin()}
function row(a){return `<tr><td>${esc(a.name)}</td><td>${esc(a.model_name)}</td><td>${esc(a.key_prefix)}…</td><td>${a.enabled?'Enabled':'Disabled'}</td><td><button onclick="toggle('${a.id}',${!a.enabled})">${a.enabled?'Disable':'Enable'}</button> <button onclick="editAccount('${a.id}','${esc(a.name)}','${esc(a.model_name)}','${esc(a.device_id||'')}')">Edit</button> <button onclick="regen('${a.id}')">New key</button> <button onclick="removeAccount('${a.id}')">Delete</button></td></tr>`}
function esc(v){return String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function load(){try{const d=await api('/admin/api/accounts');$('rows').innerHTML=d.data.map(row).join('')}catch(e){}}
async function createAccount(){try{const d=await api('/admin/api/accounts',{method:'POST',body:JSON.stringify({name:$('name').value,model_name:$('model').value,device_id:$('device').value||null})});$('message').textContent='New API key (shown once): '+d.api_key;$('message').classList.remove('hidden');$('name').value='';$('model').value='';$('device').value='';load()}catch(e){$('message').textContent=e.message;$('message').classList.remove('hidden')}}
async function toggle(id,enabled){try{const d=await api('/admin/api/accounts/'+id);await api('/admin/api/accounts/'+id,{method:'PUT',body:JSON.stringify({...d,enabled})});load()}catch(e){alert(e.message)}}
async function editAccount(id,name,model,device){const n=prompt('Account name',name);if(n===null)return;const m=prompt('Model name',model);if(m===null)return;const d=prompt('Device ID (optional)',device);if(d===null)return;try{const old=await api('/admin/api/accounts/'+id);await api('/admin/api/accounts/'+id,{method:'PUT',body:JSON.stringify({name:n,model_name:m,device_id:d||null,enabled:old.enabled})});load()}catch(e){alert(e.message)}}
async function regen(id){if(!confirm('Replace this API key? The old key will stop working.'))return;try{const d=await api('/admin/api/accounts/'+id+'/regenerate-key',{method:'POST'});$('message').textContent='New API key (shown once): '+d.api_key;$('message').classList.remove('hidden')}catch(e){alert(e.message)}}
async function removeAccount(id){if(!confirm('Delete this account?'))return;try{await api('/admin/api/accounts/'+id,{method:'DELETE'});load()}catch(e){alert(e.message)}}
api('/admin/api/accounts').then(showApp).catch(showLogin);
</script></main></body></html>"""


@app.get("/admin", response_class=HTMLResponse)
async def admin_page() -> str:
    return ADMIN_HTML


@app.post("/admin/api/login")
async def admin_login(payload: AdminLoginRequest, response: Response) -> dict[str, bool]:
    if not secrets.compare_digest(payload.username, settings.admin_username) or not secrets.compare_digest(
        payload.password, settings.admin_password
    ):
        raise HTTPException(status_code=401, detail="invalid administrator credentials")
    token = secrets.token_urlsafe(32)
    _admin_sessions[token] = time.time() + settings.admin_session_seconds
    response.set_cookie(
        "answerly_admin",
        token,
        max_age=settings.admin_session_seconds,
        httponly=True,
        samesite="strict",
    )
    return {"authenticated": True}


@app.post("/admin/api/logout")
async def admin_logout(request: Request, response: Response) -> dict[str, bool]:
    token = request.cookies.get("answerly_admin")
    if token:
        _admin_sessions.pop(token, None)
    response.delete_cookie("answerly_admin")
    return {"authenticated": False}


@app.get("/admin/api/accounts")
async def admin_accounts(request: Request) -> dict[str, Any]:
    _require_admin(request)
    return {"data": [_account_json(account) for account in accounts.list()]}


@app.get("/admin/api/accounts/{account_id}")
async def admin_account_get(account_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    account = accounts.get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")
    return _account_json(account)


@app.post("/admin/api/accounts")
async def admin_account_create(payload: AccountRequest, request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        account, api_key = accounts.create(
            name=payload.name,
            model_name=payload.model_name,
            device_id=payload.device_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _account_json(account, api_key)


@app.put("/admin/api/accounts/{account_id}")
async def admin_account_update(
    account_id: str,
    payload: AccountRequest,
    request: Request,
) -> dict[str, Any]:
    _require_admin(request)
    try:
        account = accounts.update(
            account_id,
            name=payload.name,
            model_name=payload.model_name,
            enabled=payload.enabled,
            device_id=payload.device_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _account_json(account)


@app.post("/admin/api/accounts/{account_id}/regenerate-key")
async def admin_account_regenerate(account_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        account, api_key = accounts.regenerate_key(account_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account not found") from exc
    return _account_json(account, api_key)


@app.delete("/admin/api/accounts/{account_id}")
async def admin_account_delete(account_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    if not accounts.delete(account_id):
        raise HTTPException(status_code=404, detail="account not found")
    return {"deleted": True, "id": account_id}


@app.websocket("/ws/device")
async def device_socket(websocket: WebSocket, device_id: str) -> None:
    if not _require_device_key(websocket, device_id):
        await websocket.close(code=4401, reason="invalid device credentials")
        return
    await websocket.accept()
    await manager.connect(device_id, websocket)
    try:
        while True:
            message = await websocket.receive_json()
            if not isinstance(message, dict):
                continue
            message_type = message.get("type")
            task_id = message.get("task_id")
            if message_type == "auto_reply_config":
                await manager.configure_auto_reply(
                    device_id,
                    bool(message.get("enabled", False)),
                    str(message.get("content", "")),
                )
                await websocket.send_json({"type": "auto_reply_configured", "enabled": bool(message.get("enabled", False))})
            elif message_type == "task_claim" and isinstance(task_id, str):
                result = await manager.claim(device_id, websocket, task_id)
                await websocket.send_json({"type": "task_claimed" if result == "claimed" else "task_unavailable", "task_id": task_id, "reason": result})
            elif message_type == "task_result" and isinstance(task_id, str) and isinstance(message.get("content"), str):
                await manager.resolve(device_id, websocket, task_id, {
                    "task_id": task_id,
                    "content": message["content"],
                    "finish_reason": message.get("finish_reason", "stop"),
                    "created": message.get("created", 0),
                })
            elif message_type == "task_result" and isinstance(task_id, str) and isinstance(message.get("content"), list):
                try:
                    await manager.resolve(device_id, websocket, task_id, {
                        "task_id": task_id,
                        "content": message["content"],
                        "finish_reason": message.get("finish_reason", "stop"),
                        "created": message.get("created", 0),
                    })
                except TaskError as exc:
                    await manager.reject(device_id, websocket, task_id, str(exc))
            elif message_type == "task_error" and isinstance(task_id, str):
                await manager.reject(device_id, websocket, task_id, str(message.get("message", "device rejected task")))
            elif message_type == "history_list":
                limit = int(message.get("limit", 100))
                offset = int(message.get("offset", 0))
                await websocket.send_json({
                    "type": "history_list",
                    "data": manager.history_list(limit=max(1, min(limit, 500)), offset=max(0, offset)),
                })
            elif message_type == "history_delete" and isinstance(message.get("id"), str):
                await manager.history_delete(message["id"])
            elif message_type == "history_clear":
                await manager.history_clear()
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(device_id, websocket)
