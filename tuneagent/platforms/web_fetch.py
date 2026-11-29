"""Fetch public web pages and extract readable text without a browser."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Mapping

from tuneagent.platforms.web_search import USER_AGENT

REQUEST_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 3
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CHARS = 8000
MAX_CONTENT_CHARS = 50000
ALLOWED_SCHEMES = {"http", "https"}
BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain"}
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


class WebFetchError(ValueError):
    """A safe, user-facing web fetch failure."""


class _ReadableHTMLParser(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript"}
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
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        normalized = tag.lower()
        if normalized in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if normalized == "head":
            self._in_head = True
        elif normalized == "title":
            self._in_title = True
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
        if normalized == "title":
            self._in_title = False
        elif normalized == "head":
            self._in_head = False
        elif normalized in self._BLOCK_TAGS:
            self.body_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif not self._in_head:
            self.body_parts.append(data)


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
        return super().redirect_request(req, fp, code, msg, headers, target)


def _normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _extract_html_text(value: str) -> tuple[str, str]:
    parser = _ReadableHTMLParser()
    parser.feed(value)
    parser.close()
    title = _normalize_whitespace("".join(parser.title_parts))
    body = _normalize_whitespace("".join(parser.body_parts))
    return title, body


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
        raise WebFetchError("DNS 返回了无效地址") from error

    if isinstance(address, ipaddress.IPv4Address) and (
        address in _CGNAT_NETWORK
    ):
        raise WebFetchError("拒绝访问私网、回环或云元数据地址")
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        raise WebFetchError("拒绝访问私网、回环或云元数据地址")


def _validate_remote_url(url: str) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url.strip():
        raise WebFetchError("url 必须是非空字符串")

    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise WebFetchError("仅支持 http/https 网页地址")
    if parsed.username is not None or parsed.password is not None:
        raise WebFetchError("网页地址不能包含用户名或密码")
    hostname = parsed.hostname
    if not hostname:
        raise WebFetchError("网页地址缺少主机名")

    normalized_host = hostname.rstrip(".").lower()
    if (
        normalized_host in BLOCKED_HOSTNAMES
        or normalized_host.endswith(".localhost")
    ):
        raise WebFetchError("拒绝访问本机地址")

    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as error:
        raise WebFetchError("网页地址端口无效") from error

    try:
        resolved = socket.getaddrinfo(
            normalized_host,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as error:
        raise WebFetchError(f"无法解析网页域名：{error}") from error
    if not resolved:
        raise WebFetchError("网页域名没有可用地址")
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
        raise WebFetchError(f"不支持的网页类型：{media_type or '未声明'}")

    try:
        return media_type, raw.decode(charset, errors="replace")
    except LookupError as error:
        raise WebFetchError(f"不支持的网页字符集：{charset}") from error


def _readable_content(media_type: str, text: str) -> tuple[str, str]:
    if media_type in {"text/html", "application/xhtml+xml"}:
        return _extract_html_text(text)
    if media_type == "application/json" or media_type.endswith("+json"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise WebFetchError(f"JSON 解析失败：{error.msg}") from error
        return "", json.dumps(parsed, ensure_ascii=False, indent=2)
    return "", text.strip()


def _open_url(url: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html, text/plain, application/json;q=0.9, */*;q=0.1",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        },
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    return opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS)


def _fetch_web_once(url: str, max_chars: int) -> dict[str, Any]:
    _validate_remote_url(url)
    with _open_url(url) as response:
        status = getattr(response, "status", 200)
        if not 200 <= status < 300:
            raise WebFetchError(f"网页返回 HTTP {status}")

        headers = response.headers
        content_type = headers.get("Content-Type", "")
        if not content_type:
            raise WebFetchError("网页响应缺少 Content-Type")

        final_url = response.geturl() or url
        _validate_remote_url(final_url)
        raw = response.read(MAX_RESPONSE_BYTES + 1)

    byte_limited = len(raw) > MAX_RESPONSE_BYTES
    if byte_limited:
        raw = raw[:MAX_RESPONSE_BYTES]
    media_type, text = _decode_payload(raw, content_type)
    title, content = _readable_content(media_type, text)
    truncated = byte_limited or len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    return {
        "ok": True,
        "url": url.strip(),
        "final_url": final_url,
        "title": title,
        "content": content,
        "truncated": truncated,
        "content_type": media_type,
    }


def fetch_web_safe(
    url: str,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch a page, returning a structured result or a clear error string."""

    try:
        _validate_max_chars(max_chars)
        return _fetch_web_once(url, max_chars), ""
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"
