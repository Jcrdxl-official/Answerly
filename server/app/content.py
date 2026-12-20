from __future__ import annotations

import base64
import binascii
import re
from typing import Any

MAX_IMAGES = 5
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
IMAGE_PLACEHOLDER = "[图片]"
PREVIEW_MAX_CHARS = 160

_DATA_URL_PATTERN = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")


class ContentValidationError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_type: str = "invalid_request_error",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class ImageBudget:
    def __init__(self, *, label: str = "request") -> None:
        self.label = label
        self.count = 0
        self.total_bytes = 0

    def ensure_capacity(self) -> None:
        if self.count >= MAX_IMAGES:
            raise ContentValidationError(
                f"a {self.label} may contain at most {MAX_IMAGES} images"
            )

    def add(self, size: int) -> None:
        self.ensure_capacity()
        if size > MAX_IMAGE_BYTES:
            raise ContentValidationError(
                "each image must be 10 MB or smaller",
                status_code=413,
                error_type="payload_too_large",
            )
        if self.total_bytes + size > MAX_TOTAL_IMAGE_BYTES:
            raise ContentValidationError(
                f"total image content in a {self.label} must be 10 MB or smaller",
                status_code=413,
                error_type="payload_too_large",
            )
        self.count += 1
        self.total_bytes += size


def _decode_image_base64(data: Any, *, source: str) -> bytes:
    if not isinstance(data, str) or not data:
        raise ContentValidationError(f"{source} requires base64 data")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ContentValidationError(f"{source} contains invalid base64") from exc
    if not decoded:
        raise ContentValidationError(f"{source} contains empty image data")
    return decoded


def _parse_image_data_url(url: Any) -> tuple[str, bytes]:
    if not isinstance(url, str) or not url[:5].lower() == "data:":
        raise ContentValidationError("image_url must be a data: URL with base64 image data")
    header, separator, data = url[5:].partition(",")
    if not separator:
        raise ContentValidationError("image_url must be a data: URL with base64 image data")
    parts = [part.strip().lower() for part in header.split(";") if part.strip()]
    if "base64" not in parts:
        raise ContentValidationError("image_url must use base64 encoding")
    mime_parts = [part for part in parts if part != "base64" and "=" not in part]
    if len(mime_parts) != 1:
        raise ContentValidationError("image_url must include an image mime type")
    mime_type = mime_parts[0]
    if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
        raise ContentValidationError(
            "image_url mime type must be image/jpeg, image/png, or image/webp"
        )
    return mime_type, _decode_image_base64(data, source="image_url")


def _data_url_mime(url: Any) -> str | None:
    if not isinstance(url, str) or not url[:5].lower() == "data:":
        return None
    header = url[5:].partition(",")[0]
    for part in header.split(";"):
        candidate = part.strip().lower()
        if candidate.startswith("image/"):
            return candidate
    return None


def validate_chat_messages(messages: list[dict[str, Any]]) -> None:
    budget = ImageBudget(label="request")
    for message in messages:
        if not isinstance(message, dict):
            raise ContentValidationError("each message must be an object")
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            raise ContentValidationError("message content must be a string or content array")
        for item in content:
            if not isinstance(item, dict):
                raise ContentValidationError("content items must be objects")
            item_type = item.get("type")
            if item_type == "text":
                if not isinstance(item.get("text"), str):
                    raise ContentValidationError("text content must contain a string text field")
            elif item_type == "image":
                mime_type = item.get("mime_type")
                if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
                    raise ContentValidationError(
                        "image mime_type must be image/jpeg, image/png, or image/webp"
                    )
                budget.ensure_capacity()
                decoded = _decode_image_base64(item.get("data"), source="image content")
                budget.add(len(decoded))
            elif item_type == "image_url":
                image_url = item.get("image_url")
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                budget.ensure_capacity()
                _, decoded = _parse_image_data_url(url)
                budget.add(len(decoded))
            else:
                raise ContentValidationError(
                    "content item type must be text, image, or image_url"
                )


def validate_result_content(content: Any) -> None:
    if isinstance(content, str):
        return
    if not isinstance(content, list) or not content:
        raise ContentValidationError(
            "task result content must be text or a non-empty content array"
        )
    budget = ImageBudget(label="task result")
    for item in content:
        if not isinstance(item, dict):
            raise ContentValidationError("task result content items must be objects")
        item_type = item.get("type")
        if item_type == "text":
            if not isinstance(item.get("text"), str):
                raise ContentValidationError("text content must contain a string text field")
        elif item_type == "image":
            mime_type = item.get("mime_type")
            if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
                raise ContentValidationError(
                    "image content requires a supported mime_type"
                )
            budget.ensure_capacity()
            decoded = _decode_image_base64(item.get("data"), source="image content")
            budget.add(len(decoded))
        else:
            raise ContentValidationError("content item type must be text or image")


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text: str, max_chars: int = PREVIEW_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return "…"[:max_chars]
    return text[: max_chars - 1] + "…"


def content_preview(content: Any) -> str:
    if isinstance(content, str):
        return _collapse(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                value = item.get("text")
                if isinstance(value, str) and value:
                    parts.append(_collapse(value))
            elif item_type in ("image", "image_url"):
                parts.append(IMAGE_PLACEHOLDER)
            elif "content" in item:
                nested = content_preview(item.get("content"))
                if nested:
                    parts.append(nested)
        return " ".join(part for part in parts if part)
    if isinstance(content, dict):
        if "content" in content:
            return content_preview(content.get("content"))
        return content_preview(content.get("text"))
    return ""


def build_task_preview(messages: list[dict[str, Any]]) -> str:
    last: dict[str, Any] | None = None
    for message in reversed(messages):
        if isinstance(message, dict):
            last = message
            break
    if last is None:
        return ""
    body = content_preview(last.get("content"))
    role = str(last.get("role") or "user")
    combined = f"{role}: {body}" if body else role
    return _truncate(combined)


def count_message_images(messages: list[dict[str, Any]]) -> int:
    count = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("image", "image_url"):
                count += 1
    return count


def _sanitize_text(text: str) -> str:
    return _DATA_URL_PATTERN.sub(IMAGE_PLACEHOLDER, text)


def _sanitize_dict(item: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in item.items():
        if key == "data" and isinstance(value, str) and len(value) > 128:
            continue
        if key in ("url", "image_url") and isinstance(value, str):
            clean[key] = _sanitize_text(value)
        elif key == "text" and isinstance(value, str):
            clean[key] = _sanitize_text(value)
        elif key == "content" and isinstance(value, (list, dict)):
            clean[key] = sanitize_content(value)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            clean[key] = value
    if any(key == "data" for key in item if isinstance(item.get(key), str) and len(item.get(key, "")) > 128):
        clean["omitted"] = True
    return clean


def sanitize_content(content: Any) -> Any:
    if isinstance(content, str):
        return _sanitize_text(content)
    if isinstance(content, list):
        result: list[Any] = []
        for item in content:
            if not isinstance(item, dict):
                result.append(item)
                continue
            item_type = item.get("type")
            if item_type == "image":
                clean: dict[str, Any] = {"type": "image", "omitted": True}
                mime_type = item.get("mime_type")
                if isinstance(mime_type, str):
                    clean["mime_type"] = mime_type
                result.append(clean)
            elif item_type == "image_url":
                image_url = item.get("image_url")
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                mime_type = _data_url_mime(url) or "image/jpeg"
                result.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,"},
                        "omitted": True,
                    }
                )
            elif item_type == "text":
                clean = dict(item)
                text_value = clean.get("text")
                if isinstance(text_value, str) and len(text_value) <= 100_000:
                    clean["text"] = _sanitize_text(text_value)
                elif isinstance(text_value, str):
                    clean["text"] = text_value[:100_000] + "…"
                result.append(clean)
            elif "content" in item:
                clean = dict(item)
                clean["content"] = sanitize_content(item.get("content"))
                result.append(clean)
            else:
                result.append(_sanitize_dict(item))
        return result
    if isinstance(content, dict):
        if "content" in content:
            clean = dict(content)
            clean["content"] = sanitize_content(content.get("content"))
            return clean
        return _sanitize_dict(content)
    return content


def sanitize_history_entry(entry: dict[str, Any]) -> dict[str, Any]:
    result = dict(entry)
    messages = entry.get("messages")
    if isinstance(messages, list):
        sanitized_messages = []
        for message in messages:
            if isinstance(message, dict):
                clean_message = dict(message)
                clean_message["content"] = sanitize_content(message.get("content"))
                sanitized_messages.append(clean_message)
            else:
                sanitized_messages.append(message)
        result["messages"] = sanitized_messages
    result["response"] = sanitize_content(entry.get("response"))
    result["summary"] = True
    return result
