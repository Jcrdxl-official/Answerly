# Answerly Protocol

## HTTP API

### `GET /v1/models`

Requires `Authorization: Bearer <api-key>` or `X-API-Key: <api-key>`.
Each API key is associated with an allowlist of registered devices. Each device ID is its model name. The endpoint returns every enabled device assigned to that API account, including devices that are currently offline.

Response:

```json
{
  "object": "list",
  "data": [
    {
      "id": "android-1",
      "object": "model",
      "created": 0,
      "owned_by": "answerly"
    }
  ]
}
```

### `POST /v1/chat/completions`

The request accepts the usual `model`, `messages`, and optional `temperature`, `max_tokens`, and `metadata` fields. The `model` must be a device ID returned by `/v1/models` for this API key. The server sends the task only to that device; it never broadcasts the conversation or falls back to another device. Both `stream: false` and `stream: true` are supported. Streaming emits standard Server-Sent Events after the Android client has supplied the complete manual answer; it does not generate tokens incrementally.

The server keeps each HTTP request as an independent queued task. If the selected device is offline when a request arrives, the request remains queued for that device and waits until it connects. The request waits until its task is claimed and answered, or until `RELAY_TASK_TIMEOUT_SECONDS` is reached (HTTP 504). If the selected device disconnects after claiming a task, that task returns to its waiting list when the same device reconnects.

### API account administration

The `/admin` page is protected by the administrator username and password configured with `RELAY_ADMIN_USERNAME` and `RELAY_ADMIN_PASSWORD`. It can register, enable/disable, delete, and rotate devices, and create, edit, enable/disable, delete, and regenerate API accounts. Each API account can be assigned multiple device models. Device keys and API keys are shown only when created or rotated; the server stores only their hashes. Copy device credentials into the matching APK. Rotating a device key closes its existing WebSocket connection. Configure a strong administrator password and use HTTPS in production.

On startup, each `RELAY_DEVICE_KEYS` device ID is processed at most once. Entries seed missing devices but never override SQLite credentials; an import marker also prevents a deleted legacy device from reappearing on the next restart. These variables are a migration/bootstrap path, not an override for credentials managed in `/admin`. Existing API accounts retain their keys; legacy account-device assignments are migrated when the device is registered. An account with no assigned devices exposes an empty model list until an administrator assigns one or more devices.

## Device WebSocket

Connect to:

```text
ws://host:8000/ws/device?device_id=android-1
```

Send the device key in `X-Device-Key` or `Authorization: Bearer <device-key>`. The Android client sends the ID as the `device_id` query parameter and the paired key in `X-Device-Key`. Authentication requires an enabled registered ID and its matching key; disabled devices and rotated keys cannot establish a connection.

The server sends only tasks targeted to this device:

```json
{
  "type": "task_available",
  "tasks": [
    {
      "task_id": "uuid",
      "model": "android-1",
      "messages": [{"role": "user", "content": "Hello"}],
      "created": 1730000000
    }
  ]
}
```

The Android client claims one selected task:

```json
{
  "type": "task_claim",
  "task_id": "uuid"
}
```

The server replies with `task_claimed` or `task_unavailable`. After `task_claimed`, the Android client answers:

```json
{
  "type": "task_result",
  "task_id": "uuid",
  "content": "Hello from a person",
  "finish_reason": "stop"
}
```

or rejects a task:

```json
{
  "type": "task_error",
  "task_id": "uuid",
  "message": "Unable to answer"
}
```

The server ignores unknown task IDs and rejects malformed messages. A device can claim one task at a time; other tasks remain visible and waiting.

### Image replies

The Android client can send a text-only reply as before, or a multimodal content array:

```json
{
  "type": "task_result",
  "task_id": "uuid",
  "content": [
    {"type": "text", "text": "图片回复说明"},
    {"type": "image", "mime_type": "image/png", "data": "<base64>"}
  ],
  "finish_reason": "stop"
}
```

The server accepts JPEG, PNG, and WebP images, up to 5 images per reply, 10 MB per image, and 20 MB total. The OpenAI-compatible response preserves the content array. The Android MVP selects images from the system photo picker and previews them before sending.

## Chat history

Every completed model-targeted request is persisted in SQLite. History is partitioned by `device_id`, not API account: the conversation key is based on the SHA-256 of the first `user` message text, and a follow-up on the same device updates the matching row even when a different API account made the request. The list is ordered by `updated_at` descending, and `RELAY_HISTORY_LIMIT` is applied per device.

An API key must specify `device_id` and may only access a device assigned to that account. A device key is scoped to the device authenticated by that key; the client may omit `device_id`, and a supplied ID must match the authenticated device. The Android history UI uses the device key, so the server derives its scope without an extra client parameter. WebSocket history operations are scoped to the device authenticated for that connection. Delete/clear change notifications are sent only to that device.

Existing rows with a non-null `device_id` are immediately visible only within that device partition, including rows whose `account_id` is null; no data copy or rewrite is needed. Rows whose `device_id` is null remain unassigned and are not exposed to any device. Do not infer their device from an account or message content. If later migration is needed, back up the database, verify each candidate row's routing provenance from trusted metadata, and assign only confirmed rows in an explicit transaction; leave ambiguous rows unassigned.

### `GET /v1/history?device_id=android-1&limit=100&offset=0`

Requires an API key (`Authorization: Bearer <api-key>` or `X-API-Key`) or a device key (`X-Device-Key`). API-key requests must include an assigned `device_id`; device-key requests may omit it.

```json
{
  "object": "list",
  "data": [
    {
      "id": "uuid",
      "created_at": 1730000000,
      "model": "android-1",
      "messages": [{"role": "user", "content": "Hello"}],
      "response": "Hello from a person",
      "finish_reason": "stop",
      "source": "manual",
      "device_id": "android-1"
    }
  ]
}
```

`source` is `manual` or `auto_reply`. `response` is a string, or a content array when the reply contains images.

### `GET /v1/history/{id}`

API-key requests must also include `?device_id=<assigned-device-id>`. A device-key request may omit it. Returns a single entry in that device's partition, or HTTP 404 when it does not exist in that partition.

### `DELETE /v1/history/{id}`

API-key requests must also include `?device_id=<assigned-device-id>`. A device-key request may omit it. Deletes one entry in that device's partition and sends `{"type": "history_deleted", "id": "<id>"}` only to that device's connected WebSocket.

### `DELETE /v1/history`

API-key requests must include `?device_id=<assigned-device-id>`. A device-key request may omit it. Deletes all entries in that device's partition and sends `{"type": "history_cleared"}` only to that device's connected WebSocket.

### WebSocket history messages

Devices may also manage their own history over the authenticated WebSocket:

```json
{"type": "history_list", "limit": 100, "offset": 0}
```

The server replies with `{"type": "history_list", "data": [...]}`.

```json
{"type": "history_delete", "id": "uuid"}
{"type": "history_clear"}
```

Both trigger the same device-scoped notifications as the HTTP endpoints.

### Offline auto-reply configuration

The Android client may send the following message after connecting:

```json
{
  "type": "auto_reply_config",
  "enabled": true,
  "content": "服务暂时离线，请稍后再试"
}
```

The server stores the configuration by device ID for compatibility. Model-targeted API requests always queue for the selected device until it connects or the request times out; this setting is not used as an API fallback.
