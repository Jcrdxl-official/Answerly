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
      "owned_by": "answerly",
      "input_modalities": ["text", "image"],
      "output_modalities": ["text", "image"],
      "capabilities": {
        "input_modalities": ["text", "image"],
        "output_modalities": ["text", "image"]
      },
      "architecture": {
        "modality": "text+image->text+image",
        "input_modalities": ["text", "image"],
        "output_modalities": ["text", "image"]
      }
    }
  ]
}
```

Every model declares text and image input/output modalities at the top level, under `capabilities`, and under `architecture`, so OpenAI-compatible clients that inspect any of these fields recognize that the routed Android client can accept and return images.

### `POST /v1/chat/completions`

The request accepts the usual `model`, `messages`, and optional `temperature`, `max_tokens`, and `metadata` fields. Message content may be a plain string or a content array of `text`, `image`, and `image_url` items. Inbound chat requests are validated before dispatch: JPEG, PNG, and WebP only, at most 5 images per request, 10 MB per image, and 10 MB combined decoded image bytes; invalid requests fail with HTTP 400/413 and `{"detail": {"error": {"message", "type"}}}`. The `model` must be a device ID returned by `/v1/models` for this API key. The server sends the task only to that device; it never broadcasts the conversation or falls back to another device. Both `stream: false` and `stream: true` are supported. Streaming emits standard Server-Sent Events after the Android client has supplied the complete manual answer; it does not generate tokens incrementally.

The server keeps each HTTP request as an independent queued task. If the selected device is offline when a request arrives, the server fails fast with HTTP 503 (`{"detail": {"error": {"type": "device_offline"}}}`) unless that device has an auto-reply configured, in which case the auto-reply content is returned immediately. If the device is online, the request waits until its task is claimed and answered, or until `RELAY_TASK_TIMEOUT_SECONDS` is reached (HTTP 504). If the selected device disconnects after claiming a task, that task returns to its waiting list when the same device reconnects.

### API account administration

The `/admin` page is protected by the administrator username and password configured with `RELAY_ADMIN_USERNAME` and `RELAY_ADMIN_PASSWORD`. It can register, enable/disable, delete, and rotate devices, and create, edit, enable/disable, delete, and regenerate API accounts. Each API account can be assigned multiple device models. Device keys and API keys are shown only when created or rotated; the server stores only their hashes. Copy device credentials into the matching APK. Rotating a device key closes its existing WebSocket connection. Configure a strong administrator password and use HTTPS in production.

On startup, each `RELAY_DEVICE_KEYS` device ID is processed at most once. Entries seed missing devices but never override SQLite credentials; an import marker also prevents a deleted legacy device from reappearing on the next restart. These variables are a migration/bootstrap path, not an override for credentials managed in `/admin`. Existing API accounts retain their keys; legacy account-device assignments are migrated when the device is registered. An account with no assigned devices exposes an empty model list until an administrator assigns one or more devices.

## Device WebSocket

Connect to:

```text
ws://host:8000/ws/device?device_id=android-1&protocol=2
```

The Android client defaults to `ws://0.0.0.0/ws/device` (port 8000 implied by the server's default bind). `0.0.0.0` is a wildcard bind address; the client rewrites it to `127.0.0.1` when dialing, so the default works when the relay server runs on the same device. A bare host without a path (e.g. `192.168.1.5:8000`) is completed to `/ws/device` automatically.

Send the device key in `X-Device-Key` or `Authorization: Bearer <device-key>`. The Android client sends the ID as the `device_id` query parameter and the paired key in `X-Device-Key`. Authentication requires an enabled registered ID and its matching key; disabled devices and rotated keys cannot establish a connection.

Protocol version is negotiated per connection: clients that advertise v2 with either the `X-Answerly-Protocol: 2` header or the `?protocol=2` query parameter receive the lightweight v2 payloads described below. Connections without either marker keep the legacy v1 behavior.

The server sends only tasks targeted to this device. For protocol v2 the `task_available` payload is lightweight: it lists waiting tasks without message bodies so large image tasks never cross the WebSocket as inline base64 on initial listing.

```json
{
  "type": "task_available",
  "tasks": [
    {
      "task_id": "uuid",
      "account_name": "default",
      "account_id": "acct-1",
      "model": "android-1",
      "created": 1730000000,
      "preview": "user: Hello",
      "message_count": 1,
      "image_count": 0
    }
  ]
}
```

Legacy v1 connections still receive the full `messages` array in `task_available`.

The Android client claims one selected task:

```json
{
  "type": "task_claim",
  "task_id": "uuid"
}
```

The server replies with `task_claimed` or `task_unavailable`. For protocol v2, a successful `task_claimed` includes the full `task` object (`task_id`, `account_name`, `account_id`, `model`, `messages`, `created`) so the client fetches the payload only for the task it actually claims:

```json
{
  "type": "task_claimed",
  "task_id": "uuid",
  "reason": "claimed",
  "task": {
    "task_id": "uuid",
    "model": "android-1",
    "messages": [{"role": "user", "content": "Hello"}],
    "created": 1730000000
  }
}
```

After `task_claimed`, the Android client answers:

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

When a `task_result` cannot be accepted (invalid content, expired or unclaimed task, or a task no longer active), the server replies to protocol v2 connections with:

```json
{
  "type": "task_rejected",
  "task_id": "uuid",
  "message": "task is not claimed by this device or is no longer active",
  "reason": "task_unavailable"
}
```

`reason` is `task_rejected` for `task_error`, `invalid_result` for rejected content, and `task_unavailable` when the task is no longer active. The Android client shows the message and restores the pending task so the user can retry. Legacy v1 connections do not receive this notification.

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

The server accepts JPEG, PNG, and WebP images, up to 5 images per reply, 10 MB per image, and 10 MB total decoded image bytes. Invalid results are rejected and, on protocol v2, reported with `task_rejected` (`reason: "invalid_result"`); the HTTP request fails with HTTP 502 and error type `invalid_task_result` (reason `invalid_result`). The OpenAI-compatible response preserves the content array. For compatibility with clients that read assistant images from a top-level array (for example RikkaHub), image replies also include `images` on the assistant message (non-stream) and on stream deltas, using the same `{"type": "image_url", "image_url": {"url": "data:<mime>;base64,<data>"}}` objects. In streaming mode each image is sent in its own chunk; when there is more than one image, chunks after the first include a `"\n"` text delta before the next image so clients that merge consecutive image deltas keep the images separate. The Android client sends an optional `text` item first, followed by `image` items, selects images from the system photo picker, compresses them asynchronously within the same limits, previews them before sending, and keeps the reply out of Binder transaction extras by handoff through an in-process store.

## Chat history

Every completed model-targeted request is persisted in SQLite. History is partitioned by `device_id`, not API account: the conversation key is based on the SHA-256 of the first `user` message text, and a follow-up on the same device updates the matching row even when a different API account made the request. The list is ordered by `updated_at` descending, and `RELAY_HISTORY_LIMIT` is applied per device.

An API key must specify `device_id` and may only access a device assigned to that account. A device key is scoped to the device authenticated by that key; the client may omit `device_id`, and a supplied ID must match the authenticated device. The Android history UI uses the device key, so the server derives its scope without an extra client parameter. WebSocket history operations are scoped to the device authenticated for that connection. Delete/clear change notifications are sent only to that device.

Existing rows with a non-null `device_id` are immediately visible only within that device partition, including rows whose `account_id` is null; no data copy or rewrite is needed. Rows whose `device_id` is null remain unassigned and are not exposed to any device. Do not infer their device from an account or message content. If later migration is needed, back up the database, verify each candidate row's routing provenance from trusted metadata, and assign only confirmed rows in an explicit transaction; leave ambiguous rows unassigned.

### `GET /v1/history?device_id=android-1&limit=100&offset=0&summary=1`

Requires an API key (`Authorization: Bearer <api-key>` or `X-API-Key`) or a device key (`X-Device-Key`). API-key requests must include an assigned `device_id`; device-key requests may omit it. Passing `summary=1` (or `true`/`yes`/`on`) returns sanitized entries: image `data` payloads and base64 data URLs are omitted (`"omitted": true`), long text is truncated, and `"summary": true` is added, so history lists stay small. `GET /v1/history/{id}` still returns the full entry for detail display.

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
{"type": "history_list", "limit": 100, "offset": 0, "summary": true}
```

The server replies with `{"type": "history_list", "data": [...]}`; `summary: true` applies the same sanitization as the HTTP `summary` parameter.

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

The server stores the configuration by device ID for compatibility. When the configured device is offline, model-targeted API requests for that device receive this auto-reply content immediately instead of failing with `device_offline`; if no auto-reply is configured, the request fails fast with HTTP 503.
