"""Safe image acquisition and visual evidence extraction for Agent tools."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from tuneagent.agent.llm_client import (
    MAX_VISION_IMAGE_REFERENCE_CHARS,
)
from tuneagent.platforms import web_fetch

SUPPORTED_IMAGE_CONTENT_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VISION_ANSWER_CHARS = 4000
DEFAULT_VISION_REQUEST_MODE = "base64"
_ALLOWED_REQUEST_MODES = {"base64", "url"}
_DATA_URI = re.compile(
    r"(?i)data:image/[a-z0-9.+-]+;base64,[a-z0-9+/=]+"
)
_CODE_FENCE = re.compile(
    r"^```(?:json)?\s*(.*?)\s*```$",
    re.IGNORECASE | re.DOTALL,
)
_UNREADABLE = re.compile(
    r"(?:无法辨认|无法识别|看不清|cannot\s+(?:read|determine|identify)|"
    r"unable\s+to\s+(?:read|determine|identify))",
    re.IGNORECASE,
)


class ImageInspectionError(ValueError):
    """A safe, user-facing image inspection failure."""


@dataclass(frozen=True, slots=True)
class FetchedImage:
    url: str
    final_url: str
    content_type: str
    raw: bytes = field(repr=False)

    @property
    def size_bytes(self) -> int:
        return len(self.raw)


def _sanitize_error(error: Any) -> str:
    detail = str(error).strip() or repr(error)
    detail = _DATA_URI.sub("[REDACTED_IMAGE_DATA]", detail)
    detail = re.sub(
        r"(?i)(authorization\s*:\s*)(?:bearer\s+)?[^\s,;]+",
        r"\1[REDACTED]",
        detail,
    )
    detail = re.sub(
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+",
        "Bearer [REDACTED]",
        detail,
    )
    detail = re.sub(r"\bsk-[A-Za-z0-9_-]{6,}\b", "[REDACTED]", detail)
    if len(detail) > 500:
        detail = detail[:499].rstrip() + "…"
    return detail


def _sniff_image_type(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def fetch_image_safe(url: str) -> tuple[FetchedImage | None, str]:
    """Download an image while reusing the existing web-fetch protections."""

    if not isinstance(url, str) or not url.strip():
        return None, "图片 URL 必须是非空字符串"
    requested_url = url.strip()
    try:
        web_fetch._validate_remote_url(requested_url)
        with web_fetch._open_url(requested_url) as response:
            status = getattr(response, "status", 200)
            if not 200 <= status < 300:
                raise ImageInspectionError(f"图片返回 HTTP {status}")
            headers = getattr(response, "headers", {})
            content_type_header = headers.get("Content-Type", "")
            if not content_type_header:
                raise ImageInspectionError("图片响应缺少 Content-Type")
            content_type, _ = web_fetch._content_type_parts(
                content_type_header
            )
            if content_type not in SUPPORTED_IMAGE_CONTENT_TYPES:
                raise ImageInspectionError(
                    "仅支持 PNG/JPEG/WebP/GIF 图片，收到："
                    f"{content_type or '未声明'}"
                )
            declared_size = web_fetch._content_length(headers)
            if (
                declared_size is not None
                and declared_size > MAX_IMAGE_BYTES
            ):
                raise ImageInspectionError(
                    f"原始图片超过大小上限 {MAX_IMAGE_BYTES} bytes"
                )
            final_url = str(response.geturl() or requested_url).strip()
            web_fetch._validate_remote_url(final_url)
            raw = response.read(MAX_IMAGE_BYTES + 1)
    except ImageInspectionError as error:
        return None, _sanitize_error(error)
    except Exception as error:
        return None, _sanitize_error(f"{type(error).__name__}: {error}")

    if len(raw) > MAX_IMAGE_BYTES:
        return None, f"原始图片超过大小上限 {MAX_IMAGE_BYTES} bytes"
    if not raw:
        return None, "图片内容为空"
    actual_type = _sniff_image_type(raw)
    if actual_type not in SUPPORTED_IMAGE_CONTENT_TYPES:
        return None, "图片内容不是受支持的 PNG/JPEG/WebP/GIF"
    if actual_type != content_type:
        return None, (
            f"图片内容类型不匹配：响应声明 {content_type}，"
            f"实际为 {actual_type}"
        )
    return (
        FetchedImage(
            url=requested_url,
            final_url=final_url,
            content_type=actual_type,
            raw=raw,
        ),
        "",
    )


def build_image_data_uri(image: FetchedImage) -> str:
    """Encode fetched bytes as a size-limited base64 data URI."""

    prefix = f"data:{image.content_type};base64,"
    encoded_chars = 4 * ((len(image.raw) + 2) // 3)
    if len(prefix) + encoded_chars > MAX_VISION_IMAGE_REFERENCE_CHARS:
        raise ImageInspectionError(
            "base64 图片请求体超过上限："
            f"{MAX_VISION_IMAGE_REFERENCE_CHARS} 字符"
        )
    encoded = base64.b64encode(image.raw).decode("ascii")
    data_uri = prefix + encoded
    if len(data_uri) > MAX_VISION_IMAGE_REFERENCE_CHARS:
        raise ImageInspectionError(
            "base64 图片请求体超过上限："
            f"{MAX_VISION_IMAGE_REFERENCE_CHARS} 字符"
        )
    return data_uri


def _coerce_confidence(value: Any, default: float = 0.7) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return max(0.0, min(1.0, float(value)))
    if isinstance(value, str):
        try:
            return max(0.0, min(1.0, float(value.strip())))
        except ValueError:
            return default
    return default


def parse_vision_content(content: str) -> tuple[str, float]:
    """Return only the visible answer and confidence from model content."""

    if not isinstance(content, str):
        raise ImageInspectionError("视觉模型未返回文本 content")
    cleaned = content.strip()
    fenced = _CODE_FENCE.match(cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()
    if not cleaned:
        raise ImageInspectionError("视觉模型未从图片中提取到可见内容")

    answer = cleaned
    confidence = 0.7
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        raw_answer = payload.get("answer")
        if raw_answer is None:
            raw_answer = payload.get("text")
        if isinstance(raw_answer, str) and raw_answer.strip():
            answer = raw_answer.strip()
            confidence = _coerce_confidence(payload.get("confidence"))

    if _UNREADABLE.search(answer):
        confidence = min(confidence, 0.2)
    if len(answer) > MAX_VISION_ANSWER_CHARS:
        answer = answer[: MAX_VISION_ANSWER_CHARS - 1].rstrip() + "…"
    return answer, round(confidence, 3)


def inspect_image_evidence(
    *,
    url: str,
    question: str = "",
    vision_client: Any,
    request_mode: str = DEFAULT_VISION_REQUEST_MODE,
    on_model_call: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Fetch, validate, and visually inspect one public image."""

    requested_url = str(url or "").strip()

    def failure(message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "image_url": requested_url,
            "answer": "",
            "evidence_type": "visual",
            "confidence": 0.0,
            "request_mode": request_mode,
            "error": _sanitize_error(message),
        }

    if request_mode not in _ALLOWED_REQUEST_MODES:
        return failure(f"不支持的视觉请求模式：{request_mode}")
    fetched, fetch_error = fetch_image_safe(requested_url)
    if fetched is None:
        return failure(fetch_error)
    try:
        image_reference = (
            build_image_data_uri(fetched)
            if request_mode == "base64"
            else fetched.final_url
        )
    except ImageInspectionError as error:
        return failure(str(error))

    complete_vision = getattr(vision_client, "complete_vision", None)
    if not callable(complete_vision):
        return failure("当前模型客户端不支持视觉输入")
    if on_model_call is not None:
        on_model_call()
    try:
        completion = complete_vision(
            image_reference,
            question if isinstance(question, str) else "",
        )
    except Exception as error:
        return failure(f"{type(error).__name__}: {error}")
    try:
        answer, confidence = parse_vision_content(
            getattr(completion, "content", "")
        )
    except ImageInspectionError as error:
        return failure(str(error))
    return {
        "ok": True,
        "image_url": requested_url,
        "final_url": fetched.final_url,
        "answer": answer,
        "evidence_type": "visual",
        "confidence": confidence,
        "content_type": fetched.content_type,
        "bytes": fetched.size_bytes,
        "model": str(getattr(completion, "model_name", "") or ""),
        "request_mode": request_mode,
    }
