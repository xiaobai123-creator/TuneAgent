"""Optional, opt-in Firecrawl fallback for public web pages."""

from __future__ import annotations

import contextvars
import contextlib
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

FIRECRAWL_SCRAPE_ENDPOINT = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_SEARCH_ENDPOINT = "https://api.firecrawl.dev/v2/search"
FIRECRAWL_TIMEOUT_SECONDS = 10.0
FIRECRAWL_SEARCH_TIMEOUT_SECONDS = 8.0
FIRECRAWL_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
FIRECRAWL_MAX_CONTENT_CHARS = 50000
FIRECRAWL_USER_AGENT = "TuneAgent/0.2 public-web-fetch"
FIRECRAWL_SWITCH_ENV = "TUNEAGENT_FIRECRAWL_FALLBACK"
FIRECRAWL_SEARCH_SWITCH_ENV = "FIRECRAWL_SEARCH_ENABLED"
FIRECRAWL_KEY_ENV = "FIRECRAWL_API_KEY"

_TRUE_VALUES = {"1", "true", "yes", "on", "enabled"}
_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}
_URL_USERINFO = re.compile(r"(?i)(https?://)[^/@\s]+@")
_BEARER_VALUE = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+|"
    r"(\bbearer\s+)[A-Za-z0-9._~+/=-]+"
)
_SENSITIVE_QUERY = re.compile(
    r"(?i)([?&](?:api[_-]?key|access_token|authorization|cookie|key|"
    r"refresh_token|secret|session|sessionid|token)=)[^&#\s]+"
)
_COOKIE_HEADER = re.compile(
    r"(?im)(\bcookie\s*[:=]\s*)[^\r\n]+"
)
_COMMON_KEY = re.compile(r"\b(?:fc|sk)-[A-Za-z0-9_-]{6,}\b")


class FirecrawlError(RuntimeError):
    """A sanitized, user-facing Firecrawl fallback failure."""


class FirecrawlDisabledError(FirecrawlError):
    """Firecrawl is not enabled or not configured."""


class FirecrawlAccessBoundaryError(FirecrawlError):
    """Firecrawl reported a login or access-control boundary."""


@dataclass(frozen=True, slots=True)
class FirecrawlConfig:
    """Only the public Firecrawl settings are held here."""

    api_key: str = field(default="", repr=False)
    fallback_enabled: bool = False
    search_enabled: bool = True


_RUNTIME_CONFIG: contextvars.ContextVar[FirecrawlConfig | None] = (
    contextvars.ContextVar(
        "tuneagent_firecrawl_public_config",
        default=None,
    )
)


def _parse_switch(value: str) -> bool:
    normalized = str(value or "").strip().casefold()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    return False


def _parse_search_switch(value: str) -> bool:
    normalized = str(value or "").strip().casefold()
    if normalized in _FALSE_VALUES:
        return False
    return True


def load_firecrawl_config() -> FirecrawlConfig:
    """Read only Firecrawl's explicitly allowed public configuration."""

    return FirecrawlConfig(
        api_key=os.getenv(FIRECRAWL_KEY_ENV, "").strip(),
        fallback_enabled=_parse_switch(
            os.getenv(FIRECRAWL_SWITCH_ENV, "")
        ),
        search_enabled=_parse_search_switch(
            os.getenv(FIRECRAWL_SEARCH_SWITCH_ENV, "")
        ),
    )


@contextlib.contextmanager
def firecrawl_runtime_context(config: FirecrawlConfig):
    """Pin Firecrawl configuration for a Harness request.

    The context contains only Firecrawl's explicit API key and opt-in switch.
    Harness model keys and temporary proxy URLs are deliberately not part of
    this object.
    """

    token = _RUNTIME_CONFIG.set(config)
    try:
        yield
    finally:
        _RUNTIME_CONFIG.reset(token)


def current_firecrawl_config() -> FirecrawlConfig:
    configured = _RUNTIME_CONFIG.get()
    return configured if configured is not None else load_firecrawl_config()


def firecrawl_public_status() -> dict[str, Any]:
    """Return non-secret status for diagnostics and preview output."""

    config = current_firecrawl_config()
    configured = bool(config.api_key)
    enabled = bool(config.fallback_enabled and configured)
    if enabled:
        reason = ""
    elif not config.fallback_enabled:
        reason = (
            f"Firecrawl 后备未启用；需显式设置 "
            f"{FIRECRAWL_SWITCH_ENV}=true"
        )
    else:
        reason = f"Firecrawl 后备缺少 {FIRECRAWL_KEY_ENV}"
    return {
        "enabled": enabled,
        "switch_enabled": bool(config.fallback_enabled),
        "configured": configured,
        "reason": reason,
    }


def firecrawl_fallback_enabled() -> bool:
    return bool(firecrawl_public_status()["enabled"])


def firecrawl_search_status() -> dict[str, Any]:
    """Return non-secret status for the Firecrawl search provider."""

    config = current_firecrawl_config()
    configured = bool(config.api_key)
    switch_enabled = bool(config.search_enabled)
    enabled = bool(switch_enabled and configured)
    error_type = ""
    if enabled:
        reason = ""
    elif not switch_enabled:
        error_type = "disabled_by_config"
        reason = (
            f"Firecrawl 搜索未启用；"
            f"{FIRECRAWL_SEARCH_SWITCH_ENV} 被禁用"
        )
    else:
        error_type = "missing_api_key"
        reason = f"Firecrawl 搜索缺少 {FIRECRAWL_KEY_ENV}"
    return {
        "enabled": enabled,
        "switch_enabled": switch_enabled,
        "configured": configured,
        "reason": reason,
        "error_type": error_type,
    }


def firecrawl_search_enabled() -> bool:
    return bool(firecrawl_search_status()["enabled"])


def firecrawl_runtime_secrets(
    config: FirecrawlConfig | None = None,
) -> tuple[str, ...]:
    return _runtime_secrets(
        config if config is not None else current_firecrawl_config()
    )


def redact_sensitive_text(
    value: Any,
    *,
    secrets: tuple[str, ...] = (),
    max_chars: int | None = 500,
) -> str:
    """Remove credentials and proxy userinfo from an error or trace string."""

    text = str(value or "").strip()
    if not text:
        return ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    text = _URL_USERINFO.sub(
        lambda match: f"{match.group(1)}[REDACTED]@",
        text,
    )
    text = _COOKIE_HEADER.sub(r"\1[REDACTED]", text)
    text = _BEARER_VALUE.sub(
        lambda match: (
            f"{match.group(1)}[REDACTED]"
            if match.group(1)
            else f"{match.group(2)}[REDACTED]"
        ),
        text,
    )
    text = _SENSITIVE_QUERY.sub(r"\1[REDACTED]", text)
    text = _COMMON_KEY.sub("[REDACTED]", text)
    if max_chars is not None and len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


def _runtime_secrets(config: FirecrawlConfig) -> tuple[str, ...]:
    values: list[str] = []
    for value in (
        config.api_key,
        os.getenv(FIRECRAWL_KEY_ENV, "").strip(),
    ):
        if value and value not in values:
            values.append(value)
    return tuple(values)


def _sanitize_error(
    error: Any,
    *,
    config: FirecrawlConfig,
) -> str:
    return redact_sensitive_text(
        error,
        secrets=_runtime_secrets(config),
    )


def _normalize_media_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return text.split(";", 1)[0].strip()


def _string_list(
    value: Any,
    *,
    allow_mapping_keys: tuple[str, ...],
) -> list[dict[str, str]]:
    """Normalize Firecrawl image/link arrays without trusting extra fields."""

    if not isinstance(value, list):
        return []
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        raw_url = ""
        title = ""
        if isinstance(item, str):
            raw_url = item.strip()
        elif isinstance(item, Mapping):
            for key in allow_mapping_keys:
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    raw_url = candidate.strip()
                    break
            title = str(
                item.get("title")
                or item.get("alt")
                or item.get("name")
                or ""
            ).strip()
        if not raw_url or raw_url in seen:
            continue
        seen.add(raw_url)
        results.append({"url": raw_url, "title": title[:200]})
        if len(results) >= 20:
            break
    return results


def _metadata_value(value: Any) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value).strip()[:500]
    return ""


def _response_payload(
    payload: Any,
    *,
    requested_url: str,
    config: FirecrawlConfig,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise FirecrawlError("Firecrawl 返回了非 JSON 对象")
    if payload.get("success") is False:
        detail = (
            payload.get("error")
            or payload.get("message")
            or "未提供错误详情"
        )
        raise FirecrawlError(
            "Firecrawl 抓取失败："
            + _sanitize_error(detail, config=config)
        )
    data = payload.get("data")
    if not isinstance(data, Mapping):
        if "markdown" in payload or "html" in payload or "rawHtml" in payload:
            data = payload
        else:
            raise FirecrawlError("Firecrawl 响应缺少 data 对象")

    raw_metadata = data.get("metadata")
    metadata = (
        raw_metadata if isinstance(raw_metadata, Mapping) else {}
    )
    title = _metadata_value(
        metadata.get("title")
        or metadata.get("ogTitle")
        or data.get("title")
    )
    description = _metadata_value(
        metadata.get("description")
        or metadata.get("ogDescription")
        or data.get("description")
    )
    source_url = _metadata_value(
        metadata.get("sourceURL")
        or metadata.get("sourceUrl")
        or metadata.get("url")
        or data.get("url")
    )
    status_code = metadata.get("statusCode")
    try:
        normalized_status = int(status_code)
    except (TypeError, ValueError):
        normalized_status = 200
    if normalized_status == 401:
        raise FirecrawlAccessBoundaryError(
            "目标页面需要登录或访问权限，Firecrawl 后备已停止"
        )
    if not 200 <= normalized_status < 300:
        raise FirecrawlError(
            f"Firecrawl 报告目标页面 HTTP {normalized_status}"
        )

    markdown = str(data.get("markdown") or "").strip()
    html = str(
        data.get("rawHtml")
        or data.get("html")
        or data.get("content")
        or ""
    )
    content_type = _normalize_media_type(
        metadata.get("contentType")
        or metadata.get("content_type")
    )
    if not content_type:
        content_type = "text/markdown" if markdown else "text/html"

    images = _string_list(
        data.get("images") or metadata.get("images"),
        allow_mapping_keys=("url", "src", "imageUrl", "contentUrl"),
    )
    links = _string_list(
        data.get("links") or metadata.get("links"),
        allow_mapping_keys=("url", "href"),
    )
    final_url = source_url or requested_url
    safe_metadata: dict[str, str] = {}
    for key in (
        "language",
        "publishedTime",
        "siteName",
        "ogTitle",
        "ogDescription",
    ):
        item = _metadata_value(metadata.get(key))
        if item:
            safe_metadata[key] = item
    if description:
        safe_metadata["description"] = description
    if title:
        safe_metadata["title"] = title
    safe_metadata["statusCode"] = str(normalized_status)
    return {
        "url": requested_url,
        "final_url": final_url,
        "title": title,
        "markdown": markdown,
        "html": html,
        "content_type": content_type,
        "metadata": safe_metadata,
        "images": images,
        "links": links,
    }


def _post_json(
    endpoint: str,
    payload: Mapping[str, Any],
    *,
    api_key: str,
    timeout: float,
) -> tuple[bytes, str]:
    """Perform one bounded Firecrawl scrape request."""

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": FIRECRAWL_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if not 200 <= status < 300:
                raise FirecrawlError(
                    f"Firecrawl HTTP {status}"
                )
            declared = response.headers.get("Content-Length", "")
            try:
                if int(declared) > FIRECRAWL_MAX_RESPONSE_BYTES:
                    raise FirecrawlError(
                        "Firecrawl 响应超过大小上限 "
                        f"{FIRECRAWL_MAX_RESPONSE_BYTES} bytes"
                    )
            except (TypeError, ValueError):
                pass
            raw = response.read(FIRECRAWL_MAX_RESPONSE_BYTES + 1)
            if len(raw) > FIRECRAWL_MAX_RESPONSE_BYTES:
                raise FirecrawlError(
                    "Firecrawl 响应超过大小上限 "
                    f"{FIRECRAWL_MAX_RESPONSE_BYTES} bytes"
                )
            content_type = str(
                response.headers.get("Content-Type") or ""
            )
            return raw, content_type
    except urllib.error.HTTPError as error:
        status = int(getattr(error, "code", 0) or 0)
        detail = ""
        try:
            raw_detail = error.read(2048)
            parsed = json.loads(raw_detail.decode("utf-8", errors="replace"))
            if isinstance(parsed, Mapping):
                detail = str(
                    parsed.get("error")
                    or parsed.get("message")
                    or ""
                )
        except Exception:
            detail = ""
        finally:
            try:
                error.close()
            except Exception:
                pass
        suffix = f"：{detail}" if detail else ""
        raise FirecrawlError(
            f"Firecrawl HTTP {status}{suffix}"
        ) from error
    except (TimeoutError, socket.timeout) as error:
        raise FirecrawlError("Firecrawl 请求超时") from error
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", error)
        raise FirecrawlError(
            f"Firecrawl 网络请求失败：{type(reason).__name__}: {reason}"
        ) from error


def fetch_firecrawl_public(
    url: str,
    max_chars: int,
    *,
    timeout_seconds: float = FIRECRAWL_TIMEOUT_SECONDS,
    validate_url: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Scrape one already-discovered public URL with Firecrawl.

    The caller is responsible for final result normalization and for attaching
    renderer metadata. This function enforces opt-in configuration, the target
    URL safety callback, response bounds, and credential redaction.
    """

    config = current_firecrawl_config()
    status = firecrawl_public_status()
    if not status["enabled"]:
        raise FirecrawlDisabledError(str(status["reason"]))
    if not isinstance(url, str) or not url.strip():
        raise FirecrawlError("Firecrawl 目标 URL 必须是非空字符串")
    requested_url = url.strip()
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise FirecrawlError("Firecrawl max_chars 必须是整数")
    if not 1 <= max_chars <= FIRECRAWL_MAX_CONTENT_CHARS:
        raise FirecrawlError(
            f"Firecrawl max_chars 必须在 1 到 "
            f"{FIRECRAWL_MAX_CONTENT_CHARS} 之间"
        )
    if validate_url is None:
        from tuneagent.platforms.web_fetch import _validate_remote_url

        validate_url = _validate_remote_url
    validate_url(requested_url)

    effective_timeout = max(0.2, float(timeout_seconds))
    try:
        raw, response_type = _post_json(
            FIRECRAWL_SCRAPE_ENDPOINT,
            {
                "url": requested_url,
                "formats": ["markdown", "html"],
                "onlyMainContent": True,
                "timeout": min(
                    10000,
                    max(200, int(effective_timeout * 1000)),
                ),
            },
            api_key=config.api_key,
            timeout=effective_timeout,
        )
    except FirecrawlError as error:
        raise FirecrawlError(_sanitize_error(error, config=config)) from error
    except Exception as error:
        raise FirecrawlError(
            _sanitize_error(
                f"{type(error).__name__}: {error}",
                config=config,
            )
        ) from error

    normalized_type = _normalize_media_type(response_type)
    if normalized_type and normalized_type not in {
        "application/json",
        "text/json",
    } and not normalized_type.endswith("+json"):
        raise FirecrawlError(
            f"Firecrawl 返回了不支持的内容类型：{normalized_type}"
        )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise FirecrawlError(
            _sanitize_error(
                f"Firecrawl JSON 解析失败：{type(error).__name__}",
                config=config,
            )
        ) from error
    try:
        result = _response_payload(
            payload,
            requested_url=requested_url,
            config=config,
        )
    except FirecrawlError:
        raise
    except Exception as error:
        raise FirecrawlError(
            _sanitize_error(
                f"{type(error).__name__}: {error}",
                config=config,
            )
        ) from error
    validate_url(result["final_url"])
    markdown = result["markdown"]
    result["content"] = markdown[:max_chars]
    result["truncated"] = len(markdown) > max_chars
    return result
