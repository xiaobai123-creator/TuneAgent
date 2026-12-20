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
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Mapping

from tuneagent.platforms.web_search import USER_AGENT

REQUEST_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 3
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CHARS = 8000
MAX_CONTENT_CHARS = 50000
MEDIA_HEAD_TIMEOUT_SECONDS = 4
MAX_AUTO_VERIFIED_ASSETS = 3
MAX_ASSETS = 20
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


class WebFetchError(ValueError):
    """A safe, user-facing web fetch failure."""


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


def _trusted_proxy_policy() -> _TrustedProxyPolicy | None:
    return _TRUSTED_PROXY_POLICY.get()


@dataclass(frozen=True, slots=True)
class ParsedHTML:
    title: str
    content: str
    metadata: dict[str, str]
    assets: list[dict[str, Any]]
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
        self.json_ld_blocks: list[str] = []
        self.script_count = 0
        self.script_bytes = 0
        self.app_container = False
        self._skip_depth = 0
        self._in_head = False
        self._in_body = False
        self._in_title = False
        self._in_script = False
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []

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
        if normalized == "script":
            self.script_count += 1
            self._in_script = True
            source = attr_map.get("src", "")
            self.script_bytes += len(source)
            if attr_map.get("type", "").casefold() == "application/ld+json":
                self._in_json_ld = True
                self._json_ld_parts = []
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
            return
        if normalized == "title":
            self._in_title = False
        elif normalized == "head":
            self._in_head = False
        elif normalized == "body":
            self._in_body = False
        elif normalized in self._BLOCK_TAGS:
            self.body_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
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
        return super().redirect_request(req, fp, code, msg, headers, target)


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


def _json_ld_assets(
    value: Any,
    *,
    base_url: str,
    assets: list[dict[str, Any]],
) -> None:
    if isinstance(value, list):
        for item in value:
            _json_ld_assets(item, base_url=base_url, assets=assets)
        return
    if not isinstance(value, Mapping):
        return

    raw_type = value.get("@type")
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    type_names = {str(item).casefold() for item in types if item}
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
                            }
                        )
                _json_ld_assets(
                    item,
                    base_url=base_url,
                    assets=assets,
                )
            elif isinstance(item, str) and item.strip():
                assets.append(
                    {
                        "url": item,
                        "source": f"json-ld:{key}",
                        "title": title,
                        "kind": kind,
                    }
                )

    for key, nested in value.items():
        if key in {
            "image",
            "thumbnailUrl",
            "thumbnail",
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
            )


def _finalize_assets(
    raw_assets: list[dict[str, Any]],
    base_url: str,
) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_assets:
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
                "verified": False,
                "http_status": None,
                "content_length": None,
            }
        )
        if len(assets) >= MAX_ASSETS:
            break
    return assets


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
        raise WebFetchError("DNS 返回了无效地址") from error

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
            raise WebFetchError("拒绝访问私网、回环或云元数据地址")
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
        raise WebFetchError("拒绝访问私网、回环或云元数据地址")


def _parse_ip_literal(
    hostname: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        return None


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
        or normalized_host.endswith(BLOCKED_HOST_SUFFIXES)
    ):
        raise WebFetchError("拒绝访问本机或云元数据地址")

    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as error:
        raise WebFetchError("网页地址端口无效") from error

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
    if media_type == "application/json" or media_type.endswith("+json"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise WebFetchError(f"JSON 解析失败：{error.msg}") from error
        return "", json.dumps(parsed, ensure_ascii=False, indent=2)
    return "", text.strip()


def _is_media_type(media_type: str) -> bool:
    return media_type.startswith(("image/", "video/"))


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
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(request, timeout=MEDIA_HEAD_TIMEOUT_SECONDS) as response:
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
) -> str:
    factory = playwright_factory or _default_playwright_factory
    with factory() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            try:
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
                page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=PLAYWRIGHT_TIMEOUT_MS,
                )
                return str(page.content())
            finally:
                context.close()
        finally:
            browser.close()


def _parse_rendered_html(
    html: str,
    final_url: str,
) -> ParsedHTML:
    return _extract_html_page(html, final_url)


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


def _fetch_web_once(
    url: str,
    max_chars: int,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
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
        response_media_type = _content_type_parts(content_type)[0]
        if _is_media_type(response_media_type):
            return _direct_media_result(
                url=url,
                final_url=final_url,
                media_type=response_media_type,
                content_length=_content_length(headers),
            )
        raw = response.read(MAX_RESPONSE_BYTES + 1)

    byte_limited = len(raw) > MAX_RESPONSE_BYTES
    if byte_limited:
        raw = raw[:MAX_RESPONSE_BYTES]
    media_type, text = _decode_payload(raw, content_type)
    metadata: dict[str, str] = {}
    assets: list[dict[str, Any]] = []
    renderer = "static"
    renderer_error = ""
    if media_type in {"text/html", "application/xhtml+xml"}:
        parsed = _extract_html_page(text, final_url)
        needs_browser = is_spa_shell(text) or (
            media_intent and not parsed.assets
        )
        if needs_browser and _browser_fallback_enabled():
            try:
                rendered_html = _render_with_playwright(
                    url,
                    playwright_factory=playwright_factory,
                )
                rendered = _parse_rendered_html(rendered_html, final_url)
            except Exception as error:
                renderer_error = (
                    f"{type(error).__name__}: {error}"
                )[:500]
            else:
                parsed = rendered
                renderer = "playwright"
        title = parsed.title
        content = parsed.content
        metadata = dict(parsed.metadata)
        if renderer_error:
            metadata["renderer_error"] = renderer_error
        assets = parsed.assets
        if media_intent:
            assets = _verify_media_assets(assets)
    else:
        title, content = _readable_content(media_type, text)
    truncated = byte_limited or len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    verified_asset_urls = [
        str(asset.get("url") or "")
        for asset in assets
        if asset.get("verified") is True and asset.get("url")
    ]
    return {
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


def fetch_web_safe(
    url: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    *,
    media_intent: bool = False,
    playwright_factory: Callable[[], Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch a page, returning a structured result or a clear error string."""

    try:
        _validate_max_chars(max_chars)
        return _fetch_web_once(
            url,
            max_chars,
            media_intent=media_intent,
            playwright_factory=playwright_factory,
        ), ""
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"
