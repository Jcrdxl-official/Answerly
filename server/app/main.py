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
from .content import ContentValidationError, validate_chat_messages
from .devices import Device, DeviceStore
from .history import HistoryStore
from .tasks import (
    AllDevicesDisconnected,
    DeviceOffline,
    InvalidResultError,
    NoDeviceConnected,
    TaskError,
    TaskManager,
    TaskTimedOut,
)

settings = Settings.from_env()
history = HistoryStore(settings.history_db_path, settings.history_limit)
devices = DeviceStore(settings.history_db_path)
devices.import_legacy(settings.device_keys)
accounts = AccountStore(settings.history_db_path)
accounts.migrate_legacy_device_assignments()
accounts.ensure_legacy_accounts(settings.api_keys)
manager = TaskManager(history)
app = FastAPI(title="Answerly API", version="0.1.4")
_admin_sessions: dict[str, float] = {}


class ChatRequest(BaseModel):
    model: str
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
    device_ids: list[str] = Field(default_factory=list)
    enabled: bool = True


class DeviceCreateRequest(BaseModel):
    device_id: str


class DeviceUpdateRequest(BaseModel):
    enabled: bool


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
    requested_device_id: str | None,
) -> str:
    account = accounts.find_by_key(_token(authorization, x_api_key) or "")
    if account is not None and account.enabled:
        if not requested_device_id:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": {
                        "message": "device_id is required for API-key history access",
                        "type": "invalid_request_error",
                    }
                },
            )
        if requested_device_id not in account.device_ids:
            raise HTTPException(
                status_code=403,
                detail={"error": {"message": "device is not allowed", "type": "permission_error"}},
            )
        return requested_device_id
    device = devices.find_by_key(x_device_key) if x_device_key else None
    if device is not None:
        if requested_device_id is not None and requested_device_id != device.device_id:
            raise HTTPException(
                status_code=403,
                detail={"error": {"message": "device key is scoped to another device", "type": "permission_error"}},
            )
        return device.device_id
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
        "enabled": account.enabled,
        "device_ids": list(account.device_ids),
        "key_prefix": account.key_prefix,
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }
    if api_key is not None:
        result["api_key"] = api_key
    return result


def _device_json(device: Device, device_key: str | None = None) -> dict[str, Any]:
    result = {
        "device_id": device.device_id,
        "enabled": device.enabled,
        "key_prefix": device.key_prefix,
        "created_at": device.created_at,
        "updated_at": device.updated_at,
    }
    if device_key is not None:
        result["device_key"] = device_key
    return result


def _validate_device_ids(device_ids: list[str]) -> list[str]:
    normalized = []
    for raw_id in device_ids:
        try:
            device_id = DeviceStore.validate_id(raw_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if devices.get(device_id) is None:
            raise HTTPException(status_code=400, detail=f"device not found: {device_id}")
        if device_id not in normalized:
            normalized.append(device_id)
    return normalized


def _require_device_key(websocket: WebSocket, device_id: str) -> bool:
    provided = websocket.headers.get("x-device-key") or _token(websocket.headers.get("authorization"), None)
    return bool(provided) and devices.authenticate(device_id, provided)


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


def _openai_images(content: Any) -> list[dict[str, Any]]:
    # RikkaHub and similar OpenAI-compatible clients read assistant images from a
    # top-level `images` array instead of `image_url` blocks inside `content`.
    if not isinstance(content, list):
        return []
    images = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            continue
        mime_type = item.get("mime_type", "image/jpeg")
        images.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{item['data']}"},
        })
    return images


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/models")
async def models(authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    account = _account_for_request(authorization, x_api_key)
    return {
        "object": "list",
        "data": [
            {
                "id": device_id,
                "object": "model",
                "created": 0,
                "owned_by": "answerly",
                "input_modalities": ["text", "image"],
                "output_modalities": ["text", "image"],
                "capabilities": {
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text", "image"],
                },
                "architecture": {
                    "modality": "text+image->text+image",
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text", "image"],
                },
            }
            for device_id in account.device_ids
            if devices.get(device_id, enabled_only=True) is not None
        ],
    }


@app.post("/v1/chat/completions", response_model=None)
async def chat_completions(
    request: ChatRequest,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> dict[str, Any] | StreamingResponse:
    account = _account_for_request(authorization, x_api_key)
    if request.model not in account.device_ids:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "message": "model is not available to this API key",
                    "type": "invalid_request_error",
                }
            },
        )
    if devices.get(request.model, enabled_only=True) is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "message": "model device is disabled or not registered",
                    "type": "invalid_request_error",
                }
            },
        )
    try:
        validate_chat_messages(request.messages)
    except ContentValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": {"message": str(exc), "type": exc.error_type}},
        ) from exc
    try:
        payload = request.model_dump()
        payload.update({
            "target_device_id": request.model,
            "account_id": account.id,
            "account_name": account.name,
        })
        result = await manager.dispatch(payload, settings.task_timeout_seconds)
    except NoDeviceConnected as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": str(exc), "type": "device_unavailable"}}) from exc
    except AllDevicesDisconnected as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": str(exc), "type": "device_disconnected"}}) from exc
    except DeviceOffline as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": str(exc), "type": "device_offline"}}) from exc
    except TaskTimedOut as exc:
        raise HTTPException(status_code=504, detail={"error": {"message": str(exc), "type": "timeout"}}) from exc
    except InvalidResultError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "error": {
                    "message": str(exc),
                    "type": "invalid_result",
                    "code": "invalid_task_result",
                }
            },
        ) from exc
    except TaskError as exc:
        raise HTTPException(status_code=502, detail={"error": {"message": str(exc), "type": "device_error"}}) from exc

    content = _openai_content(result["content"])
    images = _openai_images(result["content"])
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if images:
        message["images"] = images

    response = {
        "id": f"chatcmpl-{result['task_id']}",
        "object": "chat.completion",
        "created": result.get("created", 0),
        "model": request.model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": result.get("finish_reason", "stop"),
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    if not request.stream:
        return response

    chunk_id = response["id"]
    created = response["created"]

    def delta_chunks():
        if not images:
            yield {"content": content}
            return
        # RikkaHub 3.4.0 appends consecutive streamed image deltas into one image
        # unless a non-empty text delta separates them, so emit one image per delta
        # and separate additional images with a newline.
        yield {"content": content, "images": [images[0]]}
        for image in images[1:]:
            yield {"content": "\n", "images": [image]}

    def event_stream():
        role_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": request.model,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        chunks = [role_chunk]
        for delta in delta_chunks():
            chunks.append({
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": request.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            })
        chunks.append({
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": request.model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": response["choices"][0]["finish_reason"]}],
        })
        for chunk in chunks:
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/v1/history")
async def history_list(
    limit: int = 100,
    offset: int = 0,
    device_id: str | None = None,
    summary: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    history_device_id = _require_history_access(
        authorization, x_api_key, x_device_key, device_id
    )
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    summary_enabled = str(summary).strip().lower() in {"1", "true", "yes", "on"}
    items = manager.history_list(
        limit=limit,
        offset=offset,
        device_id=history_device_id,
        summary=summary_enabled,
    )
    return {"object": "list", "data": items}


@app.get("/v1/history/{entry_id}")
async def history_get(
    entry_id: str,
    device_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    history_device_id = _require_history_access(
        authorization, x_api_key, x_device_key, device_id
    )
    entry = manager.history_get(entry_id, device_id=history_device_id)
    if entry is None:
        raise HTTPException(status_code=404, detail={"error": {"message": "history entry not found", "type": "not_found"}})
    return entry


@app.delete("/v1/history/{entry_id}")
async def history_delete(
    entry_id: str,
    device_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    history_device_id = _require_history_access(
        authorization, x_api_key, x_device_key, device_id
    )
    deleted = await manager.history_delete(
        entry_id,
        device_id=history_device_id,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail={"error": {"message": "history entry not found", "type": "not_found"}})
    return {"deleted": True, "id": entry_id}


@app.delete("/v1/history")
async def history_clear(
    device_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None),
) -> dict[str, Any]:
    history_device_id = _require_history_access(
        authorization, x_api_key, x_device_key, device_id
    )
    removed = await manager.history_clear(
        device_id=history_device_id
    )
    return {"deleted": True, "removed": removed}


ADMIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Answerly 管理</title>
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;background:#f6f7f9;color:#202124}
main{background:white;border-radius:12px;padding:1.5rem;box-shadow:0 2px 12px #0001}
input,button,select{font:inherit;padding:.55rem .7rem;margin:.25rem 0} input{width:100%;box-sizing:border-box}
button{cursor:pointer;border:1px solid #bbb;border-radius:6px;background:#fff} button.primary{background:#1769e0;color:#fff;border-color:#1769e0}
table{width:100%;border-collapse:collapse;margin-top:1rem} th,td{text-align:left;padding:.65rem;border-bottom:1px solid #eee;vertical-align:top}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:.6rem}.error{color:#b00020}.key{background:#fff7d6;padding:.7rem;word-break:break-all}
.muted{color:#666;font-size:.9rem}.hidden{display:none}
select[multiple]{min-height:8rem}
.device-checks{display:flex;flex-direction:column;gap:.15rem;max-height:12rem;overflow-y:auto;border:1px solid #ddd;border-radius:6px;padding:.4rem .6rem;background:#fff}
.device-checks label{display:flex;align-items:center;gap:.45rem;margin:0;padding:.15rem 0;cursor:pointer}
.device-checks input{width:auto;margin:0}dialog{border:0;border-radius:12px;max-width:32rem;width:calc(100% - 2rem);box-shadow:0 2px 24px #0004}dialog::backdrop{background:#0006}
#tourSpot{position:fixed;border-radius:8px;box-shadow:0 0 0 9999px #0009;pointer-events:none;transition:top .25s,left .25s,width .25s,height .25s;z-index:1000}
#tourCard{position:fixed;z-index:1001;background:#fff;border-radius:10px;padding:1rem 1.1rem;max-width:22rem;box-shadow:0 4px 24px #0005}
#tourCard h3{margin:.1rem 0 .4rem}#tourCard p{margin:.2rem 0 .7rem;color:#444;font-size:.92rem}
#tourCard .tour-nav{display:flex;align-items:center;gap:.5rem}#tourCard .tour-nav .spacer{flex:1}
#tourStep{color:#666;font-size:.85rem}
@media (max-width:640px){#tourCard{left:1rem!important;right:1rem;max-width:none;bottom:1rem!important;top:auto!important}}
</style>
</head>
<body><main>
<h1>Answerly 服务端管理</h1>
<section id="login">
<p class="muted">管理员登录</p>
<input id="username" placeholder="用户名" autocomplete="username">
<input id="password" type="password" placeholder="密码" autocomplete="current-password">
<button class="primary" onclick="login()">登录</button><p id="loginError" class="error"></p>
</section>
<section id="app" class="hidden">
<button onclick="logout()">退出</button> <button onclick="startTour()">使用引导</button>
<p id="loadError" class="error"></p>
<h2>模型</h2>
<div class="grid">
<input id="newDeviceId" placeholder="模型名">
<button class="primary" onclick="createDevice()">登记模型名并生成密钥</button>
</div>
<table><thead><tr><th>模型名</th><th>密钥前缀</th><th>状态</th><th>操作</th></tr></thead><tbody id="deviceRows"></tbody></table>
<h2>API 账号</h2>
<div class="grid">
<input id="name" placeholder="API 账号名称">
<label>允许使用的设备模型（可多选）
<div id="accountDevices" class="device-checks"></div></label>
</div>
<button class="primary" onclick="createAccount()">创建 API Key</button>
<p id="secretMessage" class="key hidden" aria-live="polite"></p>
<table><thead><tr><th>名称</th><th>可用模型</th><th>API Key 前缀</th><th>状态</th><th>操作</th></tr></thead><tbody id="accountRows"></tbody></table>
</section>
<dialog id="editDialog">
<form method="dialog">
<h2>编辑 API 账号</h2>
<label>账号名称<input id="editName"></label>
<label>可用设备模型（可多选）<div id="editDevices" class="device-checks"></div></label>
<label><input id="editEnabled" type="checkbox" style="width:auto">启用 API Key</label>
<div><button type="button" onclick="saveAccountEdit()">保存</button><button>取消</button></div>
</form>
</dialog>
<div id="tourSpot" class="hidden"></div>
<div id="tourCard" class="hidden" role="dialog" aria-label="使用引导">
<h3 id="tourTitle"></h3>
<p id="tourBody"></p>
<div class="tour-nav">
<span id="tourStep"></span><span class="spacer"></span>
<button onclick="tourPrev()">上一步</button>
<button class="primary" id="tourNext" onclick="tourNextStep()">下一步</button>
<button onclick="tourEnd()">跳过</button>
</div>
</div>
<script>
const $=id=>document.getElementById(id);
let registeredDevices=[];
let editingAccountId=null;
async function api(url, options={}){const r=await fetch(url,{credentials:'same-origin',...options,headers:{'Content-Type':'application/json',...(options.headers||{})}});if(r.status===401)showLogin();const data=await r.json().catch(()=>({}));if(!r.ok)throw new Error(typeof data.detail==='string'?data.detail:(data.error?.message||'Request failed'));return data}
function showLogin(){$('login').classList.remove('hidden');$('app').classList.add('hidden')}
function showApp(){$('login').classList.add('hidden');$('app').classList.remove('hidden');load()}
async function login(){try{await api('/admin/api/login',{method:'POST',body:JSON.stringify({username:$('username').value,password:$('password').value})});showApp()}catch(e){$('loginError').textContent=e.message}}
async function logout(){await api('/admin/api/logout',{method:'POST'});showLogin()}
function esc(v){return String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function accountRow(a){const models=a.device_ids.length?a.device_ids.map(esc).join(', '):'（未分配模型）';return `<tr><td>${esc(a.name)}</td><td>${models}</td><td>${esc(a.key_prefix)}…</td><td>${a.enabled?'启用':'停用'}</td><td><button onclick="toggleAccount('${a.id}',${!a.enabled})">${a.enabled?'停用':'启用'}</button> <button onclick="editAccount('${a.id}')">编辑</button> <button onclick="regenerateAccountKey('${a.id}')">轮换 Key</button> <button onclick="removeAccount('${a.id}')">删除</button></td></tr>`}
function deviceRow(d){return `<tr><td>${esc(d.device_id)}</td><td>${esc(d.key_prefix)}…</td><td>${d.enabled?'启用':'停用'}</td><td><button onclick="toggleDevice('${esc(d.device_id)}',${!d.enabled})">${d.enabled?'停用':'启用'}</button> <button onclick="regenerateDeviceKey('${esc(d.device_id)}')">轮换密钥</button> <button onclick="removeDevice('${esc(d.device_id)}')">删除</button></td></tr>`}
function setDeviceOptions(container,selected=[]){container.innerHTML=registeredDevices.length?registeredDevices.map(d=>`<label><input type="checkbox" value="${esc(d.device_id)}"${selected.includes(d.device_id)?' checked':''}>${esc(d.device_id)}${d.enabled?'':'（已停用）'}</label>`).join(''):'<span class="muted">暂无设备，请先在上方登记</span>'}
function selectedDeviceIds(container){return Array.from(container.querySelectorAll('input[type=checkbox]:checked')).map(input=>input.value)}
function showSecret(text){$('secretMessage').textContent=text;$('secretMessage').classList.remove('hidden')}
async function load(){try{const [a,d]=await Promise.all([api('/admin/api/accounts'),api('/admin/api/devices')]);registeredDevices=d.data;setDeviceOptions($('accountDevices'));$('deviceRows').innerHTML=d.data.map(deviceRow).join('');$('accountRows').innerHTML=a.data.map(accountRow).join('');$('loadError').textContent=''}catch(e){$('loadError').textContent=e.message}}
async function createDevice(){try{const d=await api('/admin/api/devices',{method:'POST',body:JSON.stringify({device_id:$('newDeviceId').value})});showSecret('设备 '+d.device_id+' 的密钥（仅显示一次），请复制到 APK： '+d.device_key);$('newDeviceId').value='';await load()}catch(e){showSecret(e.message)}}
async function toggleDevice(id,enabled){try{await api('/admin/api/devices/'+encodeURIComponent(id),{method:'PUT',body:JSON.stringify({enabled})});await load()}catch(e){alert(e.message)}}
async function regenerateDeviceKey(id){if(!confirm('轮换后旧密钥和当前连接立即失效。继续？'))return;try{const d=await api('/admin/api/devices/'+encodeURIComponent(id)+'/regenerate-key',{method:'POST'});showSecret('设备 '+d.device_id+' 的新密钥（仅显示一次），请更新 APK： '+d.device_key)}catch(e){alert(e.message)}}
async function removeDevice(id){if(!confirm('删除设备 '+id+'？已分配的 API 账号必须先移除此模型。'))return;try{await api('/admin/api/devices/'+encodeURIComponent(id),{method:'DELETE'});await load()}catch(e){alert(e.message)}}
async function createAccount(){try{const d=await api('/admin/api/accounts',{method:'POST',body:JSON.stringify({name:$('name').value,device_ids:selectedDeviceIds($('accountDevices'))})});showSecret('API Key（仅显示一次）： '+d.api_key);$('name').value='';setDeviceOptions($('accountDevices'));await load()}catch(e){showSecret(e.message)}}
async function toggleAccount(id,enabled){try{const d=await api('/admin/api/accounts/'+id);await api('/admin/api/accounts/'+id,{method:'PUT',body:JSON.stringify({...d,enabled})});await load()}catch(e){alert(e.message)}}
async function editAccount(id){try{const a=await api('/admin/api/accounts/'+id);editingAccountId=id;$('editName').value=a.name;$('editEnabled').checked=a.enabled;setDeviceOptions($('editDevices'),a.device_ids);$('editDialog').showModal()}catch(e){alert(e.message)}}
async function saveAccountEdit(){try{await api('/admin/api/accounts/'+editingAccountId,{method:'PUT',body:JSON.stringify({name:$('editName').value,device_ids:selectedDeviceIds($('editDevices')),enabled:$('editEnabled').checked})});$('editDialog').close();await load()}catch(e){alert(e.message)}}
async function regenerateAccountKey(id){if(!confirm('轮换后旧 API Key 立即失效。继续？'))return;try{const d=await api('/admin/api/accounts/'+id+'/regenerate-key',{method:'POST'});showSecret('新 API Key（仅显示一次）： '+d.api_key)}catch(e){alert(e.message)}}
async function removeAccount(id){if(!confirm('删除此 API 账号？'))return;try{await api('/admin/api/accounts/'+id,{method:'DELETE'});await load()}catch(e){alert(e.message)}}
const TOUR_STEPS=[
{el:'newDeviceId',title:'第 1 步：登记模型',body:'输入模型名（例如 qwen-vl），点击「登记模型名并生成密钥」。生成的设备密钥只会显示一次，请立即复制填入 APK 的服务端配置。'},
{el:'deviceRows',title:'第 2 步：管理模型',body:'这里列出所有已登记的模型。可以停用、轮换密钥或删除。注意：删除前需先把该模型从所有 API 账号中移除。'},
{el:'accountDevices',title:'第 3 步：分配可用模型',body:'创建 API Key 时，在这里勾选允许使用的模型。没勾选的模型将无法通过该 Key 调用。'},
{el:'secretMessage',title:'第 4 步：复制 API Key',body:'点击「创建 API Key」后，生成的 Key 只会在这里显示一次，请立即复制保存到客户端。'},
{el:'accountRows',title:'第 5 步：管理 API 账号',body:'可以编辑账号（改名称、调整可用模型）、停用、轮换 Key 或删除。配置完成后，客户端即可通过该 Key 调用模型。'}];
let tourIndex=0;
function tourRender(){const step=TOUR_STEPS[tourIndex];const target=document.getElementById(step.el);if(!target){tourEnd();return}target.scrollIntoView({block:'center',behavior:'smooth'});const rect=target.getBoundingClientRect();const pad=6;const spot=$('tourSpot');spot.classList.remove('hidden');spot.style.top=(rect.top-pad)+'px';spot.style.left=(rect.left-pad)+'px';spot.style.width=(rect.width+pad*2)+'px';spot.style.height=(rect.height+pad*2)+'px';$('tourTitle').textContent=step.title;$('tourBody').textContent=step.body;$('tourStep').textContent=(tourIndex+1)+' / '+TOUR_STEPS.length;$('tourNext').textContent=tourIndex===TOUR_STEPS.length-1?'完成':'下一步';const card=$('tourCard');card.classList.remove('hidden');const cw=card.offsetWidth,ch=card.offsetHeight;let top=rect.bottom+12;if(top+ch>window.innerHeight-8)top=Math.max(8,rect.top-ch-12);let left=Math.min(Math.max(8,rect.left),window.innerWidth-cw-8);card.style.top=top+'px';card.style.left=left+'px'}
function startTour(){tourIndex=0;tourRender()}
function tourNextStep(){if(tourIndex>=TOUR_STEPS.length-1){tourEnd();return}tourIndex++;tourRender()}
function tourPrev(){if(tourIndex>0){tourIndex--;tourRender()}}
function tourEnd(){$('tourSpot').classList.add('hidden');$('tourCard').classList.add('hidden')}
window.addEventListener('resize',()=>{if(!$('tourCard').classList.contains('hidden'))tourRender()});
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
    device_ids = _validate_device_ids(payload.device_ids)
    try:
        account, api_key = accounts.create(
            name=payload.name,
            device_ids=device_ids,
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
    device_ids = _validate_device_ids(payload.device_ids)
    try:
        account = accounts.update(
            account_id,
            name=payload.name,
            enabled=payload.enabled,
            device_ids=device_ids,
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


@app.get("/admin/api/devices")
async def admin_devices(request: Request) -> dict[str, Any]:
    _require_admin(request)
    return {"data": [_device_json(device) for device in devices.list()]}


@app.post("/admin/api/devices")
async def admin_device_create(
    payload: DeviceCreateRequest,
    request: Request,
) -> dict[str, Any]:
    _require_admin(request)
    try:
        device, device_key = devices.create(payload.device_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    accounts.migrate_legacy_device_assignments()
    return _device_json(device, device_key)


@app.put("/admin/api/devices/{device_id}")
async def admin_device_update(
    device_id: str,
    payload: DeviceUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    _require_admin(request)
    device = devices.set_enabled(device_id, payload.enabled)
    if device is None:
        raise HTTPException(status_code=404, detail="device not found")
    if not payload.enabled:
        await manager.disconnect_device(device_id)
    return _device_json(device)


@app.post("/admin/api/devices/{device_id}/regenerate-key")
async def admin_device_regenerate(device_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    try:
        device, device_key = devices.regenerate_key(device_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="device not found") from exc
    await manager.disconnect_device(device_id)
    return _device_json(device, device_key)


@app.delete("/admin/api/devices/{device_id}")
async def admin_device_delete(device_id: str, request: Request) -> dict[str, Any]:
    _require_admin(request)
    if devices.get(device_id) is None:
        raise HTTPException(status_code=404, detail="device not found")
    if accounts.device_is_assigned(device_id):
        raise HTTPException(
            status_code=409,
            detail="device is assigned to an API account; remove those assignments first",
        )
    await manager.disconnect_device(device_id)
    try:
        if not devices.delete(device_id):
            raise HTTPException(status_code=404, detail="device not found")
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="device is assigned to an API account; remove those assignments first",
        ) from exc
    return {"deleted": True, "device_id": device_id}


def _protocol_version(websocket: WebSocket) -> int:
    raw = websocket.headers.get("x-answerly-protocol")
    if raw is None:
        raw = websocket.query_params.get("protocol")
    try:
        return 2 if int(str(raw).strip()) >= 2 else 1
    except (TypeError, ValueError):
        return 1


def _rejection_payload(task_id: str, message: str, code: str = "task_rejected") -> dict[str, Any]:
    return {
        "type": "task_rejected",
        "task_id": task_id,
        "message": message,
        "reason": code,
    }


async def _safe_send_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    try:
        await websocket.send_json(payload)
    except Exception:
        pass


@app.websocket("/ws/device")
async def device_socket(websocket: WebSocket, device_id: str) -> None:
    if not _require_device_key(websocket, device_id):
        await websocket.close(code=4401, reason="invalid device credentials")
        return
    await websocket.accept()
    protocol = _protocol_version(websocket)
    await manager.connect(device_id, websocket, protocol)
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
                await _safe_send_json(
                    websocket,
                    {"type": "auto_reply_configured", "enabled": bool(message.get("enabled", False))},
                )
            elif message_type == "task_claim" and isinstance(task_id, str):
                result = await manager.claim(device_id, websocket, task_id)
                response: dict[str, Any] = {
                    "type": "task_claimed" if result == "claimed" else "task_unavailable",
                    "task_id": task_id,
                    "reason": result,
                }
                if result == "claimed" and manager.protocol_version(websocket) >= 2:
                    claimed_task = manager.claimed_task_payload(device_id, websocket, task_id)
                    if claimed_task is not None:
                        response["task"] = claimed_task
                await _safe_send_json(websocket, response)
            elif message_type == "task_result" and isinstance(task_id, str):
                content = message.get("content")
                if not isinstance(content, (str, list)):
                    error_message = "task result content must be text or a content array"
                    rejected = await manager.reject(
                        device_id,
                        websocket,
                        task_id,
                        error_message,
                        InvalidResultError(error_message),
                    )
                    if rejected:
                        await _safe_send_json(
                            websocket,
                            _rejection_payload(task_id, error_message, "invalid_result"),
                        )
                    continue
                try:
                    resolved = await manager.resolve(device_id, websocket, task_id, {
                        "task_id": task_id,
                        "content": content,
                        "finish_reason": message.get("finish_reason", "stop"),
                        "created": message.get("created", 0),
                    })
                    if not resolved and manager.protocol_version(websocket) >= 2:
                        await _safe_send_json(
                            websocket,
                            _rejection_payload(
                                task_id,
                                "task is not claimed by this device or is no longer active",
                                "task_unavailable",
                            ),
                        )
                except TaskError as exc:
                    rejected = await manager.reject(
                        device_id,
                        websocket,
                        task_id,
                        str(exc),
                        InvalidResultError(str(exc)) if isinstance(exc, InvalidResultError) else exc,
                    )
                    if rejected:
                        await _safe_send_json(
                            websocket,
                            _rejection_payload(task_id, str(exc), "invalid_result"),
                        )
            elif message_type == "task_error" and isinstance(task_id, str):
                error_message = str(message.get("message", "device rejected task"))
                rejected = await manager.reject(device_id, websocket, task_id, error_message)
                if rejected:
                    await _safe_send_json(websocket, _rejection_payload(task_id, error_message))
            elif message_type == "history_list":
                try:
                    limit = int(message.get("limit", 100))
                    offset = int(message.get("offset", 0))
                except (TypeError, ValueError):
                    limit, offset = 100, 0
                summary_flag = bool(message.get("summary", False))
                await _safe_send_json(
                    websocket,
                    {
                        "type": "history_list",
                        "data": manager.history_list(
                            limit=max(1, min(limit, 500)),
                            offset=max(0, offset),
                            device_id=device_id,
                            summary=summary_flag,
                        ),
                    },
                )
            elif message_type == "history_delete" and isinstance(message.get("id"), str):
                await manager.history_delete(message["id"], device_id=device_id)
            elif message_type == "history_clear":
                await manager.history_clear(device_id=device_id)
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(device_id, websocket)
