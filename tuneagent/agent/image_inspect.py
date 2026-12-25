"""Safe image acquisition and visual evidence extraction for Agent tools."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

from tuneagent.agent.llm_client import (
    MAX_VISION_IMAGE_REFERENCE_CHARS,
)
from tuneagent.evidence import (
    classify_evidence_source,
    normalize_evidence_source,
)
from tuneagent.platforms import web_fetch
from tuneagent.platforms.web_auth import (
    current_web_auth_profile,
    current_web_auth_secret_values,
)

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
_EPOCH_POINT_REQUEST = re.compile(
    r"(?:前\s*10\s*个?\s*整数\s*epoch|"
    r"first\s+10\s+integer\s+epochs?|"
    r"epochs?\s+1\s*(?:到|至|to|through|[-–—~])\s*10)",
    re.IGNORECASE,
)
_CURVE_RELATION_WORD = re.compile(
    r"(?:橙|蓝|高|低|重合|相等|无法辨认|无法确认|看不清|"
    r"orange|blue|higher|lower|equal|overlap|unreadable|unclear)",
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
    for secret in current_web_auth_secret_values():
        if secret and len(secret) >= 4:
            detail = detail.replace(secret, "[REDACTED]")
    detail = re.sub(
        r"(?im)(\bcookie\s*[:=]\s*)[^\r\n]+",
        r"\1[REDACTED]",
        detail,
    )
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


def fetch_image_safe(
    url: str,
    *,
    referer: str | None = None,
) -> tuple[FetchedImage | None, str]:
    """Download an image while reusing the existing web-fetch protections."""

    if not isinstance(url, str) or not url.strip():
        return None, "图片 URL 必须是非空字符串"
    requested_url = url.strip()
    try:
        web_fetch._validate_remote_url(requested_url)
        safe_referer = str(referer or "").strip()
        if safe_referer:
            web_fetch._validate_remote_url(safe_referer)
        with (
            web_fetch._open_url(
                requested_url,
                referer=safe_referer or None,
            )
            if safe_referer
            else web_fetch._open_url(requested_url)
        ) as response:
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


_SINA_IMAGE_HOST_SUFFIXES = ("sinaimg.cn", "sinaimg.com")
_SINA_SMALL_SIZE = re.compile(r"/(?:thumbnail|small|bmiddle|middle)/")


def _upgrade_image_url(url: str) -> list[str]:
    """Return higher-resolution variants to try first, then the original.

    Sina/Weibo image CDNs serve several sizes (``thumbnail``, ``small``,
    ``middle``, ``large``...). Small sizes hurt OCR, so we prefer ``large``
    and fall back to the original URL when the larger variant fails.
    """

    text = str(url or "").strip()
    if not text:
        return []
    try:
        parsed = urlsplit(text)
    except ValueError:
        return [text]
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    if not any(
        hostname == suffix or hostname.endswith("." + suffix)
        for suffix in _SINA_IMAGE_HOST_SUFFIXES
    ):
        return [text]
    upgraded_path = _SINA_SMALL_SIZE.sub("/large/", parsed.path, count=1)
    if upgraded_path == parsed.path:
        return [text]
    upgraded = urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            upgraded_path,
            parsed.query,
            parsed.fragment,
        )
    )
    return [upgraded, text]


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


def _epoch_comparison_complete(question: str, answer: str) -> bool:
    """Require a requested epoch 1-10 comparison to cover every point."""

    if not _EPOCH_POINT_REQUEST.search(question or ""):
        return True
    text = str(answer or "")
    if not _CURVE_RELATION_WORD.search(text):
        return False
    for point in range(1, 11):
        point_label = (
            rf"(?:\bepoch\s*0?{point}\b|"
            rf"第\s*0?{point}\s*(?:个)?(?:epoch|点|轮)?|"
            rf"(?:^|[\s；;。，,])(?:--?\s*)?0?{point}"
            rf"\s*(?:[:：)）]、.、-]))"
        )
        relation = _CURVE_RELATION_WORD.pattern
        if not re.search(
            point_label + r"[^\n；;。]{0,80}" + relation,
            text,
            re.IGNORECASE | re.MULTILINE,
        ):
            return False
    return True


def _collect_image_urls(url: str, urls: list[str] | None) -> list[str]:
    """Merge a single url and an optional url list into a deduped list."""
    ordered: list[str] = []
    for value in [url, *(urls or [])]:
        text = str(value or "").strip()
        if text and text not in ordered:
            ordered.append(text)
    return ordered


def inspect_image_evidence(
    *,
    url: str,
    question: str = "",
    vision_client: Any,
    request_mode: str = DEFAULT_VISION_REQUEST_MODE,
    on_model_call: Callable[[], None] | None = None,
    referer: str = "",
    source_evidence: Mapping[str, Any] | None = None,
    urls: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch, validate, and visually inspect one or more public images."""

    target_urls = _collect_image_urls(url, urls)
    requested_url = target_urls[0] if target_urls else str(url or "").strip()

    def failure(message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "image_url": requested_url,
            "image_urls": list(target_urls),
            "answer": "",
            "evidence_type": "visual",
            "confidence": 0.0,
            "request_mode": request_mode,
            "error": _sanitize_error(message),
        }

    if request_mode not in _ALLOWED_REQUEST_MODES:
        return failure(f"不支持的视觉请求模式：{request_mode}")
    if not target_urls:
        return failure("图片 URL 必须是非空字符串")

    references: list[str] = []
    fetched_images: list[FetchedImage] = []
    fetch_diagnostics: list[dict[str, Any]] = []
    for candidate_url in target_urls:
        fetched: FetchedImage | None = None
        fetch_error = ""
        for attempt_url in _upgrade_image_url(candidate_url):
            fetched, fetch_error = fetch_image_safe(
                attempt_url,
                referer=referer or None,
            )
            if fetched is not None:
                break
        if fetched is None:
            fetch_diagnostics.append(
                {"url": candidate_url, "ok": False, "error": fetch_error}
            )
            continue
        try:
            image_reference = (
                build_image_data_uri(fetched)
                if request_mode == "base64"
                else fetched.final_url
            )
        except ImageInspectionError as error:
            fetch_diagnostics.append(
                {"url": candidate_url, "ok": False, "error": str(error)}
            )
            continue
        fetched_images.append(fetched)
        references.append(image_reference)
        fetch_diagnostics.append(
            {"url": candidate_url, "ok": True, "final_url": fetched.final_url}
        )

    if not references:
        if len(target_urls) == 1 and fetch_diagnostics:
            return failure(fetch_diagnostics[0]["error"])
        return failure(
            "所有候选图片均抓取失败："
            + "；".join(
                str(item.get("error") or "") for item in fetch_diagnostics
            )
        )
    first_fetched = fetched_images[0]

    complete_vision = getattr(vision_client, "complete_vision", None)
    if not callable(complete_vision):
        return failure("当前模型客户端不支持视觉输入")
    if on_model_call is not None:
        on_model_call()
    vision_input: str | list[str] = (
        references[0] if len(references) == 1 else references
    )
    try:
        completion = complete_vision(
            vision_input,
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
    if not _epoch_comparison_complete(
        question if isinstance(question, str) else "",
        answer,
    ):
        return failure(
            "视觉结果未逐点覆盖 epoch 1–10 的高/低或重合关系；"
            "不能只返回图例或坐标轴"
        )
    image_profile = current_web_auth_profile(first_fetched.final_url)
    fallback_evidence = classify_evidence_source(
        first_fetched.final_url,
        content_type=first_fetched.content_type,
        transport="static",
        access_mode="authenticated" if image_profile else "anonymous",
        auth_profile=image_profile.platform if image_profile else "",
    )
    if isinstance(source_evidence, Mapping):
        evidence_source = normalize_evidence_source(
            source_evidence,
            fallback_url=first_fetched.final_url,
            fallback_transport="static",
            fallback_access_mode=fallback_evidence["access_mode"],
            fallback_auth_profile=fallback_evidence["auth_profile"],
            content_type=first_fetched.content_type,
        )
        evidence_source["transport"] = "static"
    else:
        evidence_source = fallback_evidence
    return {
        "ok": True,
        "image_url": requested_url,
        "image_urls": list(target_urls),
        "final_url": first_fetched.final_url,
        "answer": answer,
        "evidence_type": "visual",
        "confidence": confidence,
        "content_type": first_fetched.content_type,
        "bytes": first_fetched.size_bytes,
        "model": str(getattr(completion, "model_name", "") or ""),
        "request_mode": request_mode,
        "fetch_diagnostics": fetch_diagnostics,
        "metadata": {"evidence_source": evidence_source},
    }
