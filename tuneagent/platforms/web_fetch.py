"""Fetch public web pages and extract readable text without a browser."""

from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Mapping

from tuneagent.evidence import (
    classify_evidence_source,
    normalize_evidence_source,
)
from tuneagent.platforms.firecrawl_fetch import (
    FIRECRAWL_TIMEOUT_SECONDS,
    FirecrawlAccessBoundaryError,
    FirecrawlError,
    fetch_firecrawl_public,
    firecrawl_fallback_enabled,
    redact_sensitive_text,
)
from tuneagent.platforms.structured_data import summarize_structured_payload
from tuneagent.platforms.web_auth import (
    WebAuthProfile,
    current_web_auth_profile,
    current_web_auth_secret_values,
)
from tuneagent.platforms.web_search import USER_AGENT

REQUEST_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 3
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CHARS = 8000
MAX_CONTENT_CHARS = 50000
MEDIA_HEAD_TIMEOUT_SECONDS = 4
MAX_AUTO_VERIFIED_ASSETS = 3
MAX_ASSETS = 20
MAX_PAGE_LINKS = 100
PLAYWRIGHT_TIMEOUT_MS = 12000
ALLOWED_SCHEMES = {"http", "https"}
BLOCKED_HOSTNAMES = {
    "instance-data",
    "instance-data.ec2.internal",
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
}
BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost")
TRUSTED_PROXY_EGRESS_PREMISE = (
    "Harness 平台代理负责出网隔离；仅在 Harness 显式受信执行上下文中，"
    "域名 DNS 交由代理端解析，显式私网 IP、localhost 和云元数据主机仍硬拦截。"
)
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_IPV6_GLOBAL_UNICAST_NETWORK = ipaddress.ip_network("2000::/3")
_IPV6_BLOCKED_NETWORKS = (
    ipaddress.ip_network("2001:2::/48"),  # benchmarking
    ipaddress.ip_network("2001:10::/28"),  # ORCHID
    ipaddress.ip_network("2001:20::/28"),  # ORCHIDv2
    ipaddress.ip_network("2001:db8::/32"),  # documentation
    ipaddress.ip_network("2002::/16"),  # 6to4 can embed private IPv4
)
_APP_CONTAINER_TOKENS = {
    "root",
    "app",
    "__next",
    "__nuxt",
    "main-app",
    "mount",
}
_IMAGE_EXTENSIONS = {
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
}
_VIDEO_EXTENSIONS = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_PAGE_LINK_HINT = re.compile(
    r"(?:下一页|上一页|下页|尾页|末页|"
    r"\bnext\b|\bprevious\b|\bprev\b|"
    r"[?&](?:page|p|pag|offset|cursor|start)=|"
    r"(?:index|page|pages)[_-]\d+\.s?html?)",
    re.IGNORECASE,
)
_LOGIN_PATH = re.compile(
    r"(?:^|/)(?:log-?in|sign-?in|passport|sso|auth(?:orize)?)(?:/|$)",
    re.IGNORECASE,
)
_LOGIN_TEXT = re.compile(
    r"(?:请先登录|请登录后|登录后(?:查看|访问|继续)|需要登录|"
    r"仅限登录用户|sign\s+in\s+to\s+continue|"
    r"log\s+in\s+to\s+(?:continue|view|access)|"
    r"authentication\s+required|access\s+denied)",
    re.IGNORECASE,
)
_PASSWORD_INPUT = re.compile(
    r"<input\b[^>]*\btype\s*=\s*['\"]?password\b",
    re.IGNORECASE,
)
_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_MAX_CONTEXT_DEPTH = 32
_DECORATIVE_CONTEXT_TOKEN = re.compile(
    r"(?:avatar|userpic|user[-_]?(?:pic|photo|image)|"
    r"profile[-_]?(?:pic|photo|image|avatar)?|portrait|headshot|"
    r"favicon|logo|sprite|emoji|badge|icon|qrcode|qr[-_]?code|"
    r"头像框|用户头像|个人头像|头像|资料图|图标|徽章|二维码|"
    r"站点图标|网站标志)",
    re.IGNORECASE,
)
_PROFILE_JSON_LD_TYPES = {"person", "organization", "profilepage"}
_SRCSET_ENTRY = re.compile(r"(\S+)(?:\s+(\d+(?:\.\d+)?)([wx]))?")


def _best_srcset_url(value: str) -> str:
    """Pick the largest width/density candidate from a srcset attribute."""

    if not isinstance(value, str) or not value.strip():
        return ""
    best_url = ""
    best_score = -1.0
    for raw_entry in value.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        match = _SRCSET_ENTRY.match(entry)
        if not match:
            continue
        url = match.group(1).strip()
        if not url:
            continue
        score = 1.0
        number = match.group(2)
        unit = match.group(3)
        if number:
            try:
                parsed = float(number)
            except ValueError:
                parsed = 1.0
            if unit == "w":
                score = parsed
            elif unit == "x":
                score = parsed * 1000.0
            else:
                score = parsed
        if score > best_score:
            best_score = score
            best_url = url
    return best_url


class WebFetchError(ValueError):
    """A safe, user-facing web fetch failure."""

    fallback_eligible = True


class WebFetchSecurityError(WebFetchError):
    """URL, DNS, redirect, or content-safety rejection."""

    fallback_eligible = False


class WebAccessBoundaryError(WebFetchError):
    """A public page requires login or another explicit access boundary."""

    fallback_eligible = False

    def __init__(
        self,
        message: str,
        *,
        access_mode: str = "anonymous",
        auth_profile: str = "",
    ) -> None:
        super().__init__(message)
        self.access_mode = access_mode
        self.auth_profile = auth_profile


class WebFetchDeadlineError(WebFetchError):
    """The per-turn research deadline has already expired."""

    fallback_eligible = False


class UnsupportedWebContentError(WebFetchError):
    """The response type cannot be read as public text."""

    fallback_eligible = False


@dataclass(frozen=True, slots=True)
class _TrustedProxyPolicy:
    source: str
    premise: str = TRUSTED_PROXY_EGRESS_PREMISE


_TRUSTED_PROXY_POLICY: contextvars.ContextVar[
    _TrustedProxyPolicy | None
] = contextvars.ContextVar(
    "tuneagent_trusted_proxy_policy",
    default=None,
)
_FETCH_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "tuneagent_fetch_deadline",
    default=None,
)
_FETCH_ATTEMPT_LOG: contextvars.ContextVar[list[dict[str, Any]] | None] = (
    contextvars.ContextVar(
        "tuneagent_fetch_attempt_log",
        default=None,
    )
)
ERROR_TEMPLATE_MAX_CHARS = 200
ARCHIVE_MIN_REMAINING_SECONDS = 5.0
ARCHIVE_AVAILABILITY_MAX_CHARS = 4000
ERROR_TEMPLATE_TITLE = re.compile(
    r"^\s*(?:提示信息|提示|错误|出错|404|not\s+found|error|"
    r"访问受限|forbidden|无效页面)\s*$",
    re.IGNORECASE,
)
ERROR_TEMPLATE_TEXT = re.compile(
    r"(?:无效的文章参数|参数无效|页面不存在|找不到页面|"
    r"404\s*not\s*found|not\s+found|访问受限|无权访问|禁止访问|"
    r"系统错误|出错了|页面已删除|内容不存在)",
    re.IGNORECASE,
)


@contextlib.contextmanager
def harness_trusted_proxy_context(*, enabled: bool):
    """Explicit Harness-only proxy egress-isolation mode."""

    if not enabled:
        yield
        return
    token = _TRUSTED_PROXY_POLICY.set(
        _TrustedProxyPolicy(source="harness-platform")
    )
    try:
        yield
    finally:
        _TRUSTED_PROXY_POLICY.reset(token)


@contextlib.contextmanager
def fetch_deadline_context(
    deadline_monotonic: float | None,
    *,
    max_fetch_seconds: float | None = None,
    attempt_log: list[dict[str, Any]] | None = None,
):
    """Bound static, Playwright, media, and Firecrawl work by one deadline."""

    effective_deadline = deadline_monotonic
    if max_fetch_seconds is not None and max_fetch_seconds > 0:
        cap_deadline = time.monotonic() + float(max_fetch_seconds)
        effective_deadline = (
            cap_deadline
            if effective_deadline is None
            else min(effective_deadline, cap_deadline)
        )
    deadline_token = _FETCH_DEADLINE.set(effective_deadline)
    log_token = _FETCH_ATTEMPT_LOG.set(
        attempt_log if attempt_log is not None else []
    )
    try:
        yield
    finally:
        _FETCH_DEADLINE.reset(deadline_token)
        _FETCH_ATTEMPT_LOG.reset(log_token)


def _remaining_fetch_seconds() -> float:
    deadline = _FETCH_DEADLINE.get()
    if deadline is None:
        return 0.0
    return max(0.0, deadline - time.monotonic())


def _record_fetch_attempt(
    stage: str,
    *,
    started: float,
    outcome: str,
    failure_kind: str = "",
    renderer: str = "",
    error: str = "",
) -> None:
    log = _FETCH_ATTEMPT_LOG.get()
    if log is None:
        return
    entry: dict[str, Any] = {
        "stage": stage,
        "attempt": len(log) + 1,
        "outcome": outcome,
        "failure_kind": failure_kind,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
    if renderer:
        entry["renderer"] = renderer
    if error:
        entry["error"] = redact_sensitive_text(
            error[:300],
            secrets=current_web_auth_secret_values(),
        )
    log.append(entry)


def _trusted_proxy_policy() -> _TrustedProxyPolicy | None:
    return _TRUSTED_PROXY_POLICY.get()


def _effective_timeout(default_seconds: float) -> float:
    deadline = _FETCH_DEADLINE.get()
    if deadline is None:
        return max(0.1, default_seconds)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WebFetchDeadlineError("已达到本轮检索时间安全上限")
    return max(0.1, min(default_seconds, remaining))


@dataclass(frozen=True, slots=True)
class ParsedHTML:
    title: str
    content: str
    metadata: dict[str, str]
    assets: list[dict[str, Any]]
    links: list[dict[str, str]]
    script_count: int
    script_bytes: int
    app_container: bool


class _ReadableHTMLParser(HTMLParser):
    _SKIP_TAGS = {"style", "noscript"}
    _BLOCK_TAGS = {
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []
        self.metadata: dict[str, str] = {}
        self.raw_assets: list[dict[str, str]] = []
        self.raw_links: list[dict[str, str]] = []
        self.json_ld_blocks: list[str] = []
        self.script_count = 0
        self.script_bytes = 0
        self.app_container = False
        self._anchor_stack: list[dict[str, Any]] = []
        self._element_stack: list[dict[str, str]] = []
        self._skip_depth = 0
        self._in_head = False
        self._in_body = False
        self._in_title = False
        self._in_script = False
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []

    def _push_context(
        self,
        tag: str,
        attrs: Mapping[str, str],
    ) -> None:
        self._element_stack.append(
            {
                "tag": tag,
                "class": attrs.get("class", ""),
                "id": attrs.get("id", ""),
                "role": attrs.get("role", ""),
                "aria-label": attrs.get("aria-label", ""),
            }
        )
        if len(self._element_stack) > _MAX_CONTEXT_DEPTH:
            del self._element_stack[: len(self._element_stack) - _MAX_CONTEXT_DEPTH]

    def _pop_context(self, tag: str) -> None:
        for index in range(len(self._element_stack) - 1, -1, -1):
            if self._element_stack[index]["tag"] == tag:
                del self._element_stack[index:]
                return

    def _is_decorative_context(self, attrs: Mapping[str, str]) -> bool:
        parts: list[str] = []
        for entry in self._element_stack[-8:]:
            parts.extend(
                entry.get(key, "")
                for key in ("class", "id", "role", "aria-label")
            )
        parts.extend(
            attrs.get(key, "")
            for key in ("class", "id", "role", "aria-label")
        )
        return bool(
            _DECORATIVE_CONTEXT_TOKEN.search(" ".join(parts))
        )

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        normalized = tag.lower()
        attr_map = {
            str(key).lower(): str(value or "")
            for key, value in attrs
        }
        if normalized in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if normalized not in _VOID_TAGS:
            self._push_context(normalized, attr_map)
        if normalized == "script":
            self.script_count += 1
            self._in_script = True
            source = attr_map.get("src", "")
            self.script_bytes += len(source)
            if attr_map.get("type", "").casefold() == "application/ld+json":
                self._in_json_ld = True
                self._json_ld_parts = []
            return
        if normalized == "a" and self._in_body:
            href = attr_map.get("href", "").strip()
            if href:
                self._anchor_stack.append(
                    {
                        "href": href,
                        "rel": attr_map.get("rel", "").strip(),
                        "parts": [],
                    }
                )
            return
        if normalized == "head":
            self._in_head = True
        elif normalized == "title":
            self._in_title = True
        elif normalized == "body":
            self._in_body = True
        elif normalized == "meta":
            key = (
                attr_map.get("property")
                or attr_map.get("name")
                or ""
            ).casefold()
            value = attr_map.get("content", "").strip()
            if key and value:
                self.metadata[key] = value
        elif normalized == "link":
            rel = attr_map.get("rel", "").casefold()
            href = attr_map.get("href", "").strip()
            if "canonical" in rel and href:
                self.metadata["canonical"] = href
        elif normalized in {"img", "video", "source"}:
            self._add_asset_tag(normalized, attr_map)
        elif self._is_app_container(attr_map):
            self.app_container = True
        elif normalized in self._BLOCK_TAGS:
            self.body_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if normalized in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if normalized == "script":
            if self._in_json_ld:
                self.json_ld_blocks.append("".join(self._json_ld_parts))
                self._in_json_ld = False
                self._json_ld_parts = []
            self._in_script = False
            self._pop_context(normalized)
            return
        if normalized == "a":
            if self._anchor_stack:
                anchor = self._anchor_stack.pop()
                self.raw_links.append(
                    {
                        "url": str(anchor["href"]),
                        "text": _normalize_whitespace(
                            "".join(anchor["parts"])
                        )[:300],
                        "rel": str(anchor["rel"]),
                    }
                )
            self._pop_context(normalized)
            return
        if normalized == "title":
            self._in_title = False
        elif normalized == "head":
            self._in_head = False
        elif normalized == "body":
            self._in_body = False
        elif normalized in self._BLOCK_TAGS:
            self.body_parts.append(" ")
        self._pop_context(normalized)

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._anchor_stack and self._in_body and not self._in_script:
            self._anchor_stack[-1]["parts"].append(data)
        if self._in_script:
            self.script_bytes += len(data)
            if self._in_json_ld:
                self._json_ld_parts.append(data)
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_body:
            self.body_parts.append(data)

    @staticmethod
    def _is_app_container(attrs: Mapping[str, str]) -> bool:
        tokens: set[str] = set()
        for key in ("id", "class"):
            for value in re.split(r"\s+", attrs.get(key, "")):
                if value:
                    tokens.add(value.casefold())
        return bool(tokens & _APP_CONTAINER_TOKENS)

    def _add_asset_tag(
        self,
        tag: str,
        attrs: Mapping[str, str],
    ) -> None:
        if tag == "img":
            decorative = self._is_decorative_context(attrs)
            for key in ("srcset", "data-srcset"):
                best = _best_srcset_url(attrs.get(key, ""))
                if best:
                    self.raw_assets.append(
                        {
                            "url": best,
                            "source": f"img:{key}",
                            "title": (
                                attrs.get("alt")
                                or attrs.get("title")
                                or ""
                            ),
                            "kind": "image",
                            "decorative": decorative,
                        }
                    )
            for key in ("src", "data-src", "data-original"):
                value = attrs.get(key, "").strip()
                if value:
                    self.raw_assets.append(
                        {
                            "url": value,
                            "source": f"img:{key}",
                            "title": (
                                attrs.get("alt")
                                or attrs.get("title")
                                or ""
                            ),
                            "kind": "image",
                            "decorative": decorative,
                        }
                    )
            return
        source = attrs.get("src", "").strip()
        if source:
            self.raw_assets.append(
                {
                    "url": source,
                    "source": tag,
                    "title": attrs.get("title", ""),
                    "kind": "video",
                    "decorative": False,
                }
            )


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect target before opening it."""

    def __init__(self) -> None:
        super().__init__()
        self.redirect_count = 0

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> urllib.request.Request | None:
        self.redirect_count += 1
        if self.redirect_count > MAX_REDIRECTS:
            raise WebFetchError(f"重定向次数超过上限 {MAX_REDIRECTS}")
        target = urllib.parse.urljoin(req.full_url, newurl)
        _validate_remote_url(target)
        redirected = super().redirect_request(
            req,
            fp,
            code,
            msg,
            headers,
            target,
        )
        if redirected is not None:
            _remove_request_header(redirected, "Cookie")
            _remove_request_header(redirected, "Referer")
            _apply_authenticated_headers(redirected, target)
        return redirected


def _remove_request_header(
    request: urllib.request.Request,
    name: str,
) -> None:
    key = name.title()
    request.headers.pop(key, None)
    request.unredirected_hdrs.pop(key, None)


def _apply_authenticated_headers(
    request: urllib.request.Request,
    url: str,
    *,
    referer: str | None = None,
) -> WebAuthProfile | None:
    profile = current_web_auth_profile(url)
    if profile is not None:
        request.add_unredirected_header("Cookie", profile.cookie_header)
    if referer:
        clean_referer = str(referer).strip()
        if clean_referer and not re.search(r"[\x00-\x1f\x7f]", clean_referer):
            request.add_unredirected_header("Referer", clean_referer)
    return profile


def _normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _media_type_from_url(url: str, kind: str) -> str:
    suffix = urllib.parse.urlsplit(url).path.casefold()
    for extension, media_type in (
        *_IMAGE_EXTENSIONS.items(),
        *_VIDEO_EXTENSIONS.items(),
    ):
        if suffix.endswith(extension):
            return media_type
    return "image" if kind == "image" else "video"


def _resolve_media_url(value: str, base_url: str) -> str:
    candidate = urllib.parse.urljoin(base_url, value.strip())
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in ALLOWED_SCHEMES
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc,
            parsed.path,
            parsed.query,
            "",
        )
    )


def _resolve_page_link(value: str, base_url: str) -> str:
    raw = str(value or "").strip()
    if not raw or raw.startswith("#"):
        return ""
    candidate = urllib.parse.urljoin(base_url, raw)
    try:
        parsed = urllib.parse.urlsplit(candidate)
        parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in ALLOWED_SCHEMES
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc,
            parsed.path or "/",
            parsed.query,
            "",
        )
    )


def _json_ld_assets(
    value: Any,
    *,
    base_url: str,
    assets: list[dict[str, Any]],
    decorative: bool = False,
) -> None:
    if isinstance(value, list):
        for item in value:
            _json_ld_assets(
                item,
                base_url=base_url,
                assets=assets,
                decorative=decorative,
            )
        return
    if not isinstance(value, Mapping):
        return

    raw_type = value.get("@type")
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    type_names = {str(item).casefold() for item in types if item}
    node_decorative = bool(
        decorative or (type_names & _PROFILE_JSON_LD_TYPES)
    )
    title = str(
        value.get("name")
        or value.get("headline")
        or value.get("caption")
        or ""
    ).strip()

    media_keys: list[tuple[str, str]] = []
    if "image" in value:
        media_keys.append(("image", "image"))
    if "thumbnailUrl" in value or "thumbnail" in value:
        media_keys.append(("thumbnailUrl", "image"))
    if "logo" in value:
        media_keys.append(("logo", "image"))
    if "video" in value:
        media_keys.append(("video", "video"))
    if type_names & {"imageobject", "videoobject"}:
        media_keys.extend(
            [
                ("contentUrl", "video" if "videoobject" in type_names else "image"),
                ("url", "video" if "videoobject" in type_names else "image"),
            ]
        )

    for key, kind in media_keys:
        raw = value.get(key)
        values = raw if isinstance(raw, list) else [raw]
        for item in values:
            if isinstance(item, Mapping):
                nested_title = str(
                    item.get("name")
                    or item.get("caption")
                    or title
                ).strip()
                for nested_key in ("contentUrl", "url", "thumbnailUrl"):
                    nested = item.get(nested_key)
                    if isinstance(nested, str) and nested.strip():
                        assets.append(
                            {
                                "url": nested,
                                "source": f"json-ld:{key}",
                                "title": nested_title,
                                "kind": kind,
                                "decorative": node_decorative,
                            }
                        )
                _json_ld_assets(
                    item,
                    base_url=base_url,
                    assets=assets,
                    decorative=node_decorative,
                )
            elif isinstance(item, str) and item.strip():
                assets.append(
                    {
                        "url": item,
                        "source": f"json-ld:{key}",
                        "title": title,
                        "kind": kind,
                        "decorative": node_decorative,
                    }
                )

    for key, nested in value.items():
        if key in {
            "image",
            "thumbnailUrl",
            "thumbnail",
            "logo",
            "video",
            "contentUrl",
            "url",
        }:
            continue
        if isinstance(nested, (Mapping, list)):
            _json_ld_assets(
                nested,
                base_url=base_url,
                assets=assets,
                decorative=node_decorative,
            )


def _finalize_assets(
    raw_assets: list[dict[str, Any]],
    base_url: str,
) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    ordered = sorted(
        raw_assets,
        key=lambda raw: bool(raw.get("decorative")),
    )
    for raw in ordered:
        url = _resolve_media_url(str(raw.get("url") or ""), base_url)
        if not url or url in seen:
            continue
        seen.add(url)
        kind = str(raw.get("kind") or "image")
        assets.append(
            {
                "url": url,
                "media_type": _media_type_from_url(url, kind),
                "source": str(raw.get("source") or ""),
                "title": str(raw.get("title") or ""),
                "decorative": bool(raw.get("decorative")),
                "verified": False,
                "http_status": None,
                "content_length": None,
            }
        )
        if len(assets) >= MAX_ASSETS:
            break
    return assets


def _finalize_links(
    raw_links: list[dict[str, str]],
    base_url: str,
) -> list[dict[str, str]]:
    prioritized: list[dict[str, str]] = []
    ordinary: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_links:
        url = _resolve_page_link(str(raw.get("url") or ""), base_url)
        if not url or url in seen:
            continue
        seen.add(url)
        link = {
            "url": url,
            "text": _normalize_whitespace(
                str(raw.get("text") or "")
            )[:300],
            "rel": _normalize_whitespace(
                str(raw.get("rel") or "")
            )[:100],
        }
        if _PAGE_LINK_HINT.search(
            f"{url} {link['text']} {link['rel']}"
        ):
            prioritized.append(link)
        else:
            ordinary.append(link)
        if len(prioritized) + len(ordinary) >= MAX_PAGE_LINKS * 5:
            break
    return (prioritized + ordinary)[:MAX_PAGE_LINKS]


def _extract_html_page(value: str, base_url: str) -> ParsedHTML:
    parser = _ReadableHTMLParser()
    parser.feed(value)
    parser.close()
    title = _normalize_whitespace("".join(parser.title_parts))
    body = _normalize_whitespace("".join(parser.body_parts))
    metadata = {
        key: _normalize_whitespace(raw)
        for key, raw in parser.metadata.items()
        if _normalize_whitespace(raw)
    }
    raw_assets = list(parser.raw_assets)
    page_title = metadata.get("og:title") or title
    for key, kind in (
        ("og:image", "image"),
        ("twitter:image", "image"),
        ("og:video", "video"),
    ):
        if key in metadata:
            raw_assets.append(
                {
                    "url": metadata[key],
                    "source": key,
                    "title": page_title,
                    "kind": kind,
                }
            )
    for block in parser.json_ld_blocks:
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            continue
        _json_ld_assets(
            payload,
            base_url=base_url,
            assets=raw_assets,
        )

    canonical = metadata.get("canonical", "")
    if canonical:
        metadata["canonical_url"] = (
            urllib.parse.urljoin(base_url, canonical)
        )
    if "og:description" in metadata:
        metadata.setdefault("description", metadata["og:description"])
    if "description" in metadata:
        metadata.setdefault("description", metadata["description"])
    if "og:site_name" in metadata:
        metadata["site_name"] = metadata["og:site_name"]

    return ParsedHTML(
        title=title,
        content=body,
        metadata=metadata,
        assets=_finalize_assets(raw_assets, base_url),
        links=_finalize_links(parser.raw_links, base_url),
        script_count=parser.script_count,
        script_bytes=parser.script_bytes,
        app_container=parser.app_container,
    )


def is_spa_shell(html: str) -> bool:
    """Return whether HTML is a script-heavy app shell with little text."""

    if not isinstance(html, str) or not html.strip():
        return False
    parsed = _extract_html_page(html, "https://example.invalid/")
    visible_chars = len(parsed.content)
    script_heavy = (
        parsed.script_count >= 3
        or parsed.script_bytes >= 2000
    )
    return (
        parsed.app_container
        and visible_chars < 80
        and script_heavy
    )


def _validate_max_chars(max_chars: int) -> None:
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise WebFetchError("max_chars must be an integer")
    if not 1 <= max_chars <= MAX_CONTENT_CHARS:
        raise WebFetchError(
            f"max_chars must be between 1 and {MAX_CONTENT_CHARS}"
        )


def _validate_public_address(raw_address: str) -> None:
    normalized = raw_address.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError as error:
        raise WebFetchSecurityError("DNS 返回了无效地址") from error

    if isinstance(address, ipaddress.IPv4Address):
        if (
            address in _CGNAT_NETWORK
            or not address.is_global
            or address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
        ):
            raise WebFetchSecurityError("拒绝访问私网、回环或云元数据地址")
        return

    if (
        address not in _IPV6_GLOBAL_UNICAST_NETWORK
        or any(address in network for network in _IPV6_BLOCKED_NETWORKS)
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_site_local
    ):
        raise WebFetchSecurityError("拒绝访问私网、回环或云元数据地址")


def _parse_ip_literal(
    hostname: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        return None


def _validate_remote_url(url: str) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url.strip():
        raise WebFetchSecurityError("url 必须是非空字符串")

    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise WebFetchSecurityError("仅支持 http/https 网页地址")
    if parsed.username is not None or parsed.password is not None:
        raise WebFetchSecurityError("网页地址不能包含用户名或密码")
    hostname = parsed.hostname
    if not hostname:
        raise WebFetchSecurityError("网页地址缺少主机名")

    normalized_host = hostname.rstrip(".").lower()
    if (
        normalized_host in BLOCKED_HOSTNAMES
        or normalized_host.endswith(BLOCKED_HOST_SUFFIXES)
    ):
        raise WebFetchSecurityError("拒绝访问本机或云元数据地址")

    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as error:
        raise WebFetchSecurityError("网页地址端口无效") from error

    trusted_proxy = _trusted_proxy_policy()
    bypass_proxy = False
    if trusted_proxy is not None:
        try:
            bypass_proxy = urllib.request.proxy_bypass(normalized_host)
        except OSError:
            bypass_proxy = False
    if trusted_proxy is not None and not bypass_proxy:
        literal = _parse_ip_literal(normalized_host)
        if literal is not None:
            _validate_public_address(str(literal))
        return parsed

    try:
        resolved = socket.getaddrinfo(
            normalized_host,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as error:
        raise WebFetchSecurityError(f"无法解析网页域名：{error}") from error
    if not resolved:
        raise WebFetchSecurityError("网页域名没有可用地址")
    for entry in resolved:
        _validate_public_address(entry[4][0])
    return parsed


def _content_type_parts(content_type: str) -> tuple[str, str]:
    match = re.search(
        r"charset\s*=\s*[\"']?([^;\"'\s]+)",
        content_type,
        flags=re.IGNORECASE,
    )
    charset = match.group(1) if match else "utf-8-sig"
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type, charset


def _decode_payload(raw: bytes, content_type: str) -> tuple[str, str]:
    media_type, charset = _content_type_parts(content_type)
    supported = (
        media_type.startswith("text/")
        or media_type in {
            "application/json",
            "application/xhtml+xml",
            "application/xml",
        }
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )
    if not supported:
        raise UnsupportedWebContentError(
            f"不支持的网页类型：{media_type or '未声明'}"
        )

    try:
        return media_type, raw.decode(charset, errors="replace")
    except LookupError as error:
        raise WebFetchError(f"不支持的网页字符集：{charset}") from error


def _readable_content(media_type: str, text: str) -> tuple[str, str]:
    if media_type == "application/json" or media_type.endswith("+json"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise WebFetchError(f"JSON 解析失败：{error.msg}") from error
        return "", json.dumps(parsed, ensure_ascii=False, indent=2)
    return "", text.strip()


def _is_media_type(media_type: str) -> bool:
    return media_type.startswith(("image/", "video/"))


def _is_supported_text_media_type(media_type: str) -> bool:
    return bool(
        media_type.startswith("text/")
        or media_type in {
            "application/json",
            "application/xhtml+xml",
            "application/xml",
        }
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )


def _looks_like_login_wall(
    final_url: str,
    *,
    html: str = "",
    content: str = "",
) -> bool:
    try:
        parsed = urllib.parse.urlsplit(final_url)
    except ValueError:
        parsed = None
    if parsed is not None:
        hostname = (parsed.hostname or "").casefold()
        if hostname.startswith(("login.", "signin.", "passport.")):
            return True
        if _LOGIN_PATH.search(parsed.path or ""):
            if (
                parsed.query
                or len(content.strip()) < 1200
                or _LOGIN_TEXT.search(content)
            ):
                return True
    if html and _PASSWORD_INPUT.search(html):
        if _LOGIN_TEXT.search(content) or len(content.strip()) < 1200:
            return True
    if _LOGIN_TEXT.search(content) and len(content.strip()) < 1200:
        return True
    return False


def _content_length(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("Content-Length", "")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def _direct_media_result(
    *,
    url: str,
    final_url: str,
    media_type: str,
    content_length: int | None,
) -> dict[str, Any]:
    artifact = {
        "type": "media",
        "url": final_url,
        "media_type": media_type,
        "content_length": content_length,
        "verified": True,
    }
    asset = {
        "url": final_url,
        "media_type": media_type,
        "source": "direct",
        "title": "",
        "verified": True,
        "http_status": 200,
        "content_length": content_length,
    }
    return {
        "ok": True,
        "url": url.strip(),
        "final_url": final_url,
        "title": "",
        "content": "",
        "truncated": False,
        "content_type": media_type,
        "renderer": "static",
        "metadata": {},
        "assets": [asset],
        "verified_asset_urls": [final_url],
        "artifact": artifact,
    }


def _head_media(asset: Mapping[str, Any]) -> dict[str, Any]:
    url = str(asset.get("url") or "")
    verified = dict(asset)
    _validate_remote_url(url)
    request = urllib.request.Request(
        url,
        method="HEAD",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/*, video/*;q=0.9, */*;q=0.1",
        },
    )
    _apply_authenticated_headers(request, url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(
        request,
        timeout=_effective_timeout(MEDIA_HEAD_TIMEOUT_SECONDS),
    ) as response:
        status = getattr(response, "status", 200)
        final_url = response.geturl() or url
        _validate_remote_url(final_url)
        content_type = response.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        verified["http_status"] = status
        verified["content_length"] = _content_length(response.headers)
        if not 200 <= status < 300 or not _is_media_type(media_type):
            verified["verified"] = False
            verified["verification_error"] = (
                f"HTTP {status}, content-type={media_type or '未声明'}"
            )
            return verified
        verified["url"] = final_url
        verified["media_type"] = media_type
        verified["verified"] = True
        return verified


def _verify_media_assets(
    assets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not assets:
        return assets
    result = [dict(asset) for asset in assets]
    targets = result[:MAX_AUTO_VERIFIED_ASSETS]
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(targets),
        thread_name_prefix="tuneagent-media-head",
    ) as executor:
        futures = []
        for asset in targets:
            request_context = contextvars.copy_context()
            futures.append(
                executor.submit(request_context.run, _head_media, asset)
            )
        for index, future in enumerate(futures):
            try:
                result[index] = future.result()
            except Exception as error:
                result[index]["verified"] = False
                result[index]["verification_error"] = (
                    f"{type(error).__name__}: {error}"
                )
    return result


def _browser_fallback_enabled() -> bool:
    value = os.getenv("TUNEAGENT_BROWSER_FALLBACK", "true").strip().lower()
    return value not in {"0", "false", "no", "off", "disabled"}


def _default_playwright_factory() -> Any:
    from playwright.sync_api import sync_playwright

    return sync_playwright()


def _render_with_playwright(
    url: str,
    *,
    playwright_factory: Callable[[], Any] | None = None,
    final_url_sink: Callable[[str], None] | None = None,
) -> str:
    factory = playwright_factory or _default_playwright_factory
    with factory() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1280, "height": 800},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});"
            )
            try:
                profile = current_web_auth_profile(url)
                if profile is not None:
                    add_cookies = getattr(context, "add_cookies", None)
                    if not callable(add_cookies):
                        raise WebFetchError(
                            "Playwright 上下文不支持登录态 Cookie 注入"
                        )
                    cookies = [
                        {
                            "name": name,
                            "value": value,
                            "domain": "." + domain,
                            "path": "/",
                            "secure": True,
                            "sameSite": "Lax",
                        }
                        for domain in profile.domains
                        for name, value in profile.cookie_pairs
                    ]
                    add_cookies(cookies)
                page = context.new_page()
                route_context = contextvars.copy_context()

                def route_handler(route: Any) -> None:
                    try:
                        route_context.run(
                            _validate_remote_url,
                            route.request.url,
                        )
                    except Exception:
                        route.abort()
                    else:
                        route.continue_()

                page.route("**/*", route_handler)
                timeout_ms = max(
                    1,
                    int(
                        _effective_timeout(
                            PLAYWRIGHT_TIMEOUT_MS / 1000
                        )
                        * 1000
                    ),
                )
                page.goto(
                    url,
                    wait_until="load",
                    timeout=timeout_ms,
                )
                # SPAs (e.g. Zhihu) often trigger client-side redirects or
                # renders after the load event; settle briefly before reading.
                try:
                    page.wait_for_load_state(
                        "networkidle",
                        timeout=min(timeout_ms, 6000),
                    )
                except Exception:
                    pass
                if final_url_sink is not None:
                    current_url = str(getattr(page, "url", "") or "").strip()
                    if current_url:
                        _validate_remote_url(current_url)
                        final_url_sink(current_url)
                content = ""
                for _attempt in range(3):
                    try:
                        content = str(page.content())
                        break
                    except Exception:
                        page.wait_for_timeout(500)
                return content
            finally:
                context.close()
        finally:
            browser.close()


def _parse_rendered_html(
    html: str,
    final_url: str,
) -> ParsedHTML:
    return _extract_html_page(html, final_url)


def _access_boundary_error(
    url: str,
    *,
    initial_profile: WebAuthProfile | None = None,
) -> WebAccessBoundaryError:
    profile = current_web_auth_profile(url) or initial_profile
    if profile is not None:
        return WebAccessBoundaryError(
            "目标页面在已配置登录态下仍要求登录或访问权限；"
            "已停止，不继续绕过",
            access_mode="authenticated",
            auth_profile=profile.platform,
        )
    return WebAccessBoundaryError(
        "目标页面需要登录或访问权限；未配置对应登录态，"
        "已停止，未继续绕过",
        access_mode="anonymous",
        auth_profile="",
    )


def _attach_evidence_metadata(
    result: dict[str, Any],
    *,
    transport: str,
) -> dict[str, Any]:
    metadata = result.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        result["metadata"] = metadata
    final_url = str(
        result.get("final_url") or result.get("url") or ""
    )
    if transport == "firecrawl":
        access_mode = "anonymous"
        auth_profile = ""
    else:
        profile = current_web_auth_profile(final_url)
        access_mode = "authenticated" if profile else "anonymous"
        auth_profile = profile.platform if profile else ""
    metadata["evidence_source"] = normalize_evidence_source(
        metadata.get("evidence_source"),
        fallback_url=final_url,
        fallback_transport=transport,
        fallback_access_mode=access_mode,
        fallback_auth_profile=auth_profile,
        title=str(result.get("title") or ""),
        content_type=str(result.get("content_type") or ""),
    )
    return result


def _open_url(
    url: str,
    *,
    referer: str | None = None,
) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html, text/plain, application/json;q=0.9, */*;q=0.1",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        },
    )
    _apply_authenticated_headers(
        request,
        url,
        referer=referer,
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    return opener.open(
        request,
        timeout=_effective_timeout(REQUEST_TIMEOUT_SECONDS),
    )


def _fetch_web_once(
    url: str,
    max_chars: int,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    _validate_remote_url(url)
    initial_profile = current_web_auth_profile(url)
    with _open_url(url) as response:
        status = getattr(response, "status", 200)
        if status == 401:
            raise _access_boundary_error(
                url,
                initial_profile=initial_profile,
            )
        if not 200 <= status < 300:
            raise WebFetchError(f"网页返回 HTTP {status}")

        headers = response.headers
        content_type = headers.get("Content-Type", "")
        if not content_type:
            raise WebFetchError("网页响应缺少 Content-Type")

        final_url = response.geturl() or url
        _validate_remote_url(final_url)
        response_media_type = _content_type_parts(content_type)[0]
        if _is_media_type(response_media_type):
            return _attach_evidence_metadata(
                _direct_media_result(
                    url=url,
                    final_url=final_url,
                    media_type=response_media_type,
                    content_length=_content_length(headers),
                ),
                transport="static",
            )
        raw = response.read(MAX_RESPONSE_BYTES + 1)

    byte_limited = len(raw) > MAX_RESPONSE_BYTES
    if byte_limited:
        raw = raw[:MAX_RESPONSE_BYTES]
    media_type, text = _decode_payload(raw, content_type)
    metadata: dict[str, Any] = {}
    assets: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    renderer = "static"
    renderer_error = ""
    fallback_reason = ""
    if media_type in {"text/html", "application/xhtml+xml"}:
        parsed = _extract_html_page(text, final_url)
        static_login_wall = _looks_like_login_wall(
            final_url,
            html=text,
            content=parsed.content,
        )
        effective_profile = (
            current_web_auth_profile(final_url) or initial_profile
        )
        if static_login_wall and effective_profile is None:
            raise _access_boundary_error(
                final_url,
                initial_profile=initial_profile,
            )
        source_is_shell = is_spa_shell(text)
        needs_browser = (
            source_is_shell
            or (media_intent and not parsed.assets)
            or static_login_wall
        )
        if needs_browser and _browser_fallback_enabled():
            try:
                rendered_final_urls: list[str] = []
                rendered_html = _render_with_playwright(
                    url,
                    playwright_factory=playwright_factory,
                    final_url_sink=rendered_final_urls.append,
                )
                if rendered_final_urls:
                    final_url = rendered_final_urls[-1]
                rendered = _parse_rendered_html(rendered_html, final_url)
                if _looks_like_login_wall(
                    final_url,
                    html=rendered_html,
                    content=rendered.content,
                ):
                    raise _access_boundary_error(
                        final_url,
                        initial_profile=(
                            current_web_auth_profile(final_url)
                            or initial_profile
                        ),
                    )
            except Exception as error:
                if isinstance(error, WebAccessBoundaryError):
                    raise
                renderer_error = (
                    f"{type(error).__name__}: {error}"
                )[:500]
            else:
                parsed = rendered
                renderer = "playwright"
        if static_login_wall and renderer != "playwright":
            error = _access_boundary_error(
                final_url,
                initial_profile=effective_profile,
            )
            if renderer_error:
                error = WebAccessBoundaryError(
                    f"{error}（带登录态浏览器渲染失败：{renderer_error}）",
                    access_mode=error.access_mode,
                    auth_profile=error.auth_profile,
                )
            raise error
        title = parsed.title
        content = parsed.content
        metadata = dict(parsed.metadata)
        if renderer_error:
            metadata["renderer_error"] = renderer_error
        assets = parsed.assets
        links = parsed.links
        if media_intent:
            assets = _verify_media_assets(assets)
        if not content.strip():
            fallback_reason = "empty_body"
        elif renderer_error and needs_browser:
            fallback_reason = "browser_failed"
        elif source_is_shell and renderer != "playwright":
            fallback_reason = "js_shell"
    else:
        title, content = _readable_content(media_type, text)
        if not content.strip():
            fallback_reason = "empty_body"
    truncated = byte_limited or len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    structured_summary = summarize_structured_payload(content, media_type)
    if structured_summary:
        metadata["structured_data_summary"] = structured_summary
    verified_asset_urls = [
        str(asset.get("url") or "")
        for asset in assets
        if asset.get("verified") is True and asset.get("url")
    ]
    if links:
        metadata["page_links"] = links
    result = {
        "ok": True,
        "url": url.strip(),
        "final_url": final_url,
        "title": title,
        "content": content,
        "truncated": truncated,
        "content_type": media_type,
        "renderer": renderer,
        "metadata": metadata,
        "assets": assets,
        "verified_asset_urls": verified_asset_urls,
        "artifact": None,
    }
    if fallback_reason:
        result["_fallback_reason"] = fallback_reason
    return _attach_evidence_metadata(
        result,
        transport=renderer,
    )


def _public_error_detail(error: Any) -> str:
    detail = f"{type(error).__name__}: {error}"
    if isinstance(error, WebAccessBoundaryError):
        detail += (
            f" [access_mode={error.access_mode}; "
            f"auth_profile={error.auth_profile or '-'}]"
        )
    return redact_sensitive_text(
        detail,
        secrets=current_web_auth_secret_values(),
    )


def _firecrawl_result(
    url: str,
    max_chars: int,
    *,
    media_intent: bool,
) -> dict[str, Any]:
    timeout = _effective_timeout(FIRECRAWL_TIMEOUT_SECONDS)
    scraped = fetch_firecrawl_public(
        url,
        max_chars,
        timeout_seconds=timeout,
        validate_url=_validate_remote_url,
    )
    final_url = str(scraped.get("final_url") or url).strip()
    _validate_remote_url(final_url)
    content_type = _content_type_parts(
        str(scraped.get("content_type") or "text/html")
    )[0]
    if not _is_supported_text_media_type(content_type):
        raise UnsupportedWebContentError(
            f"Firecrawl 返回不支持的网页类型：{content_type or '未声明'}"
        )

    html = str(scraped.get("html") or "")
    parsed = (
        _extract_html_page(html, final_url)
        if html
        else None
    )
    title = str(scraped.get("title") or "") or (
        parsed.title if parsed is not None else ""
    )
    content = str(scraped.get("content") or "")
    if not content.strip() and parsed is not None:
        content = parsed.content
    if _looks_like_login_wall(
        final_url,
        html=html,
        content=content,
    ):
        raise WebAccessBoundaryError(
            "Firecrawl 返回了登录页或访问权限边界；已停止，"
            "未使用 Cookie 或继续绕过"
        )
    if not content.strip():
        raise FirecrawlError("Firecrawl 后备返回空正文")

    raw_assets: list[dict[str, Any]] = []
    if parsed is not None:
        for asset in parsed.assets:
            raw_assets.append(
                {
                    "url": str(asset.get("url") or ""),
                    "source": str(asset.get("source") or "html"),
                    "title": str(asset.get("title") or ""),
                    "kind": (
                        "video"
                        if str(asset.get("media_type") or "").startswith(
                            "video/"
                        )
                        else "image"
                    ),
                    "decorative": bool(asset.get("decorative")),
                }
            )
    for item in scraped.get("images") or []:
        if isinstance(item, Mapping):
            raw_assets.append(
                {
                    "url": str(item.get("url") or ""),
                    "source": "firecrawl:image",
                    "title": str(item.get("title") or ""),
                    "kind": "image",
                }
            )
    assets = _finalize_assets(raw_assets, final_url)
    if media_intent:
        assets = _verify_media_assets(assets)

    raw_links: list[dict[str, str]] = []
    if parsed is not None:
        raw_links.extend(parsed.links)
    for item in scraped.get("links") or []:
        if isinstance(item, Mapping):
            raw_links.append(
                {
                    "url": str(item.get("url") or ""),
                    "text": str(item.get("title") or ""),
                    "rel": "",
                }
            )
    links = _finalize_links(raw_links, final_url)

    truncated = bool(scraped.get("truncated")) or len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    metadata: dict[str, Any] = {}
    raw_metadata = scraped.get("metadata")
    if isinstance(raw_metadata, Mapping):
        metadata.update(
            {
                str(key): str(value)
                for key, value in raw_metadata.items()
                if isinstance(key, str)
                and isinstance(value, (str, int, float))
                and not isinstance(value, bool)
            }
        )
    if parsed is not None:
        for key, value in parsed.metadata.items():
            metadata.setdefault(key, value)
    if links:
        metadata["page_links"] = links
    structured_summary = summarize_structured_payload(content, content_type)
    if structured_summary:
        metadata["structured_data_summary"] = structured_summary
    metadata["primary_renderer"] = "static_or_playwright"
    verified_asset_urls = [
        str(asset.get("url") or "")
        for asset in assets
        if asset.get("verified") is True and asset.get("url")
    ]
    result = {
        "ok": True,
        "url": url.strip(),
        "final_url": final_url,
        "title": title,
        "content": content,
        "truncated": truncated,
        "content_type": content_type,
        "renderer": "firecrawl",
        "metadata": metadata,
        "assets": assets,
        "verified_asset_urls": verified_asset_urls,
        "artifact": None,
    }
    return _attach_evidence_metadata(
        result,
        transport="firecrawl",
    )


def _classify_fetch_error(error: Any) -> str:
    if isinstance(error, WebFetchDeadlineError):
        return "deadline_exceeded"
    if isinstance(error, WebAccessBoundaryError):
        return "access_boundary"
    if isinstance(error, WebFetchSecurityError):
        return "security"
    if isinstance(error, UnsupportedWebContentError):
        return "unsupported_content"
    status = getattr(error, "code", None)
    if not isinstance(status, int) or isinstance(status, bool):
        status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        if status == 401:
            return "access_boundary"
        if status == 408:
            return "timeout"
        if 500 <= status < 600:
            return "http_5xx"
        if 400 <= status < 500:
            return "http_4xx"
    return _classify_fetch_error_text(str(error))


def _classify_fetch_error_text(detail: str) -> str:
    text = str(detail or "").casefold()
    if "已达到本轮检索时间安全上限" in detail or "deadline" in text:
        return "deadline_exceeded"
    if (
        "登录" in detail
        or "访问权限" in detail
        or "access_mode=" in text
        or "访问边界" in detail
    ):
        return "access_boundary"
    if "timed out" in text or "timeout" in text or "超时" in detail:
        return "timeout"
    if (
        "connection" in text
        or "reset by peer" in text
        or "refused" in text
        or "unreachable" in text
        or "网络请求失败" in detail
    ):
        return "connection"
    if re.search(r"http(?:\s+error)?\s+5\d\d", text):
        return "http_5xx"
    if re.search(r"http(?:\s+error)?\s+4\d\d", text):
        return "http_4xx"
    if "json 解析失败" in detail:
        return "parse_error"
    if "不支持的" in detail:
        return "unsupported_content"
    return "error"


def _is_retryable_failure_kind(kind: str) -> bool:
    return kind in {"timeout", "connection", "http_5xx"}


def _fetch_web_safe_once(
    url: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
) -> tuple[dict[str, Any] | None, str, str]:
    """Run one static/Playwright/Firecrawl attempt and classify failure."""

    try:
        _validate_max_chars(max_chars)
        _validate_remote_url(url)
    except Exception as error:
        return None, _public_error_detail(error), _classify_fetch_error(error)

    primary: dict[str, Any] | None = None
    primary_error: Exception | None = None
    try:
        primary = _fetch_web_once(
            url,
            max_chars,
            media_intent=media_intent,
            playwright_factory=playwright_factory,
        )
    except WebAccessBoundaryError as error:
        return None, _public_error_detail(error), "access_boundary"
    except urllib.error.HTTPError as error:
        if error.code == 401:
            return (
                None,
                _public_error_detail(_access_boundary_error(url)),
                "access_boundary",
            )
        if not getattr(error, "fallback_eligible", True):
            return (
                None,
                _public_error_detail(error),
                _classify_fetch_error(error),
            )
        primary_error = error
    except Exception as error:
        if not getattr(error, "fallback_eligible", True):
            return (
                None,
                _public_error_detail(error),
                _classify_fetch_error(error),
            )
        primary_error = error

    fallback_reason = ""
    if primary is not None:
        fallback_reason = str(primary.pop("_fallback_reason", ""))
        if not fallback_reason:
            return primary, "", ""

    if not firecrawl_fallback_enabled():
        if primary is not None:
            return primary, "", ""
        assert primary_error is not None
        return (
            None,
            _public_error_detail(primary_error),
            _classify_fetch_error(primary_error),
        )

    try:
        result = _firecrawl_result(
            url,
            max_chars,
            media_intent=media_intent,
        )
    except FirecrawlAccessBoundaryError as error:
        return (
            None,
            _public_error_detail(WebAccessBoundaryError(str(error))),
            "access_boundary",
        )
    except WebAccessBoundaryError as error:
        return None, _public_error_detail(error), "access_boundary"
    except Exception as fallback_error:
        if primary_error is not None:
            primary_detail = _public_error_detail(primary_error)
        else:
            source_renderer = (
                str(primary.get("renderer") or "static")
                if primary is not None
                else "static"
            )
            primary_detail = (
                f"{fallback_reason or 'empty'} "
                f"(renderer={source_renderer})"
            )
        fallback_kind = _classify_fetch_error(fallback_error)
        primary_kind = (
            _classify_fetch_error(primary_error)
            if primary_error is not None
            else ""
        )
        if _is_retryable_failure_kind(fallback_kind):
            failure_kind = fallback_kind
        elif _is_retryable_failure_kind(primary_kind):
            failure_kind = primary_kind
        else:
            failure_kind = fallback_kind
        return (
            None,
            "主抓取未取得可读正文："
            f"{primary_detail}；Firecrawl 后备失败："
            f"{_public_error_detail(fallback_error)}",
            failure_kind,
        )

    metadata = result.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        result["metadata"] = metadata
    metadata["firecrawl_fallback"] = "success"
    if primary is not None:
        metadata["primary_renderer"] = str(
            primary.get("renderer") or "static"
        )
        metadata["primary_fallback_reason"] = fallback_reason
    elif primary_error is not None:
        metadata["primary_renderer"] = "static_or_playwright"
        metadata["primary_error"] = _public_error_detail(primary_error)
    return result, "", ""


def is_probable_error_page(result: Mapping[str, Any]) -> bool:
    """Detect short generic error templates that may hide an archived copy."""

    content = str(result.get("content") or "").strip()
    title = str(result.get("title") or "").strip()
    if len(content) > ERROR_TEMPLATE_MAX_CHARS:
        return False
    if title and (
        ERROR_TEMPLATE_TITLE.search(title)
        or ERROR_TEMPLATE_TEXT.search(title)
    ):
        return True
    return bool(
        content
        and len(content) < 160
        and ERROR_TEMPLATE_TEXT.search(content)
    )


def _is_archive_host(url: str) -> bool:
    try:
        hostname = (urllib.parse.urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return hostname == "archive.org" or hostname.endswith(".archive.org")


def _fetch_archive_snapshot(
    original_url: str,
    max_chars: int,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
    original_error: str = "",
) -> dict[str, Any]:
    availability_url = (
        "https://archive.org/wayback/available?url="
        + urllib.parse.quote(original_url, safe="")
    )
    availability = _fetch_web_once(
        availability_url,
        ARCHIVE_AVAILABILITY_MAX_CHARS,
        media_intent=False,
        playwright_factory=playwright_factory,
    )
    payload = json.loads(str(availability.get("content") or ""))
    closest = (
        payload.get("archived_snapshots", {}).get("closest", {})
        if isinstance(payload, Mapping)
        else {}
    )
    if not isinstance(closest, Mapping):
        closest = {}
    if str(closest.get("available", "true")).casefold() == "false":
        raise WebFetchError("公开存档没有可用快照")
    snapshot_url = str(closest.get("url") or "").strip()
    if not snapshot_url or not _is_archive_host(snapshot_url):
        raise WebFetchError("公开存档未返回有效的 archive.org 快照地址")
    _validate_remote_url(snapshot_url)
    snapshot = _fetch_web_once(
        snapshot_url,
        max_chars,
        media_intent=media_intent,
        playwright_factory=playwright_factory,
    )
    fallback_reason = str(snapshot.pop("_fallback_reason", ""))
    if fallback_reason or not str(snapshot.get("content") or "").strip():
        raise WebFetchError("公开存档快照未返回可读正文")
    metadata = snapshot.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        snapshot["metadata"] = metadata
    metadata["archive_original_url"] = original_url
    metadata["archive_snapshot_url"] = snapshot_url
    metadata["archive_primary_error"] = original_error[:300]
    metadata["archive_fallback"] = "success"
    return _attach_evidence_metadata(snapshot, transport="static")


def fetch_web_safe(
    url: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch a page, returning a structured result or a clear error string."""

    deadline_active = _FETCH_DEADLINE.get() is not None
    attempt_log = _FETCH_ATTEMPT_LOG.get()
    max_attempts = 2 if deadline_active else 1
    last_error = ""
    for attempt_index in range(max_attempts):
        started = time.perf_counter()
        result, error, failure_kind = _fetch_web_safe_once(
            url,
            max_chars,
            media_intent=media_intent,
            playwright_factory=playwright_factory,
        )
        if result is not None and deadline_active and is_probable_error_page(result):
            remaining = _remaining_fetch_seconds()
            if remaining >= ARCHIVE_MIN_REMAINING_SECONDS:
                archive_started = time.perf_counter()
                try:
                    snapshot = _fetch_archive_snapshot(
                        url,
                        max_chars,
                        media_intent=media_intent,
                        playwright_factory=playwright_factory,
                        original_error=(
                            f"{result.get('title') or ''} "
                            f"{str(result.get('content') or '')[:120]}"
                        ).strip(),
                    )
                except Exception as archive_error:
                    _record_fetch_attempt(
                        "archive",
                        started=archive_started,
                        outcome="error",
                        failure_kind=_classify_fetch_error(archive_error),
                        error=_public_error_detail(archive_error),
                    )
                else:
                    _record_fetch_attempt(
                        "archive",
                        started=archive_started,
                        outcome="success",
                        renderer=str(snapshot.get("renderer") or "static"),
                    )
                    result = snapshot
                    error = ""
                    failure_kind = ""
        if result is not None:
            _record_fetch_attempt(
                "fetch",
                started=started,
                outcome="success",
                renderer=str(result.get("renderer") or "static"),
            )
            if attempt_log is not None:
                metadata = result.get("metadata")
                if not isinstance(metadata, dict):
                    metadata = {}
                    result["metadata"] = metadata
                metadata["fetch_diagnostics"] = {
                    "attempts": [dict(item) for item in attempt_log],
                    "total_elapsed_ms": int(
                        (time.perf_counter() - started) * 1000
                    ),
                }
            return result, ""
        _record_fetch_attempt(
            "fetch",
            started=started,
            outcome="error",
            failure_kind=failure_kind,
            error=error,
        )
        last_error = error
        if (
            not deadline_active
            or attempt_index + 1 >= max_attempts
            or not _is_retryable_failure_kind(failure_kind)
        ):
            break
        remaining = _remaining_fetch_seconds()
        if remaining <= 1.0:
            break
        time.sleep(min(0.1, max(0.0, remaining - 0.5)))
    return None, last_error
