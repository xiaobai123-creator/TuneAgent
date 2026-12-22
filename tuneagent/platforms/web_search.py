"""Search public web pages through fused search APIs and RSS backend."""

from __future__ import annotations

import concurrent.futures
import contextvars
import datetime as dt
import functools
import html
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib

from tuneagent.platforms.firecrawl_fetch import (
    FIRECRAWL_MAX_RESPONSE_BYTES,
    FIRECRAWL_SEARCH_ENDPOINT,
    FIRECRAWL_SEARCH_TIMEOUT_SECONDS,
    current_firecrawl_config,
    firecrawl_runtime_secrets,
    firecrawl_search_status,
    redact_sensitive_text,
)

BING_RSS_ENDPOINT = "https://cn.bing.com/search"
TAVILY_SEARCH_ENDPOINT = "https://api.tavily.com/search"
DEEPSEEK_SEARCH_ENDPOINT = "https://api.deepseek.com/v1/tools/search"
BING_REQUEST_TIMEOUT_SECONDS = 8
TAVILY_REQUEST_TIMEOUT_SECONDS = 10
DEEPSEEK_REQUEST_TIMEOUT_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = BING_REQUEST_TIMEOUT_SECONDS
MAX_RETRIES = 1
RETRY_DELAY_SECONDS = 0.5
SNIPPET_LIMIT = 200
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_TRACKING_QUERY_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_RANKING_CONFIG_PATH = _PROJECT_ROOT / "config" / "search_ranking.toml"
_FRESHNESS_QUERY = re.compile(
    r"(?:最新|近期|最近|今天|今日|昨天|本周|本月|当前|"
    r"发布|更新|刚刚|latest|recent|today|new)",
    re.IGNORECASE,
)
_TRUE_ENV_VALUES = {"1", "true", "yes", "on", "enabled"}
_FALSE_ENV_VALUES = {"0", "false", "no", "off", "disabled"}


class SearchBackendRequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        error_type: str = "http",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.error_type = error_type


def _env_enabled(name: str, *, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in _TRUE_ENV_VALUES:
        return True
    if value in _FALSE_ENV_VALUES:
        return False
    return default


def _is_timeout_error(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(error, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    text = str(error).casefold()
    return "timed out" in text or "timeout" in text


@functools.lru_cache(maxsize=1)
def _ranking_config() -> dict:
    with _RANKING_CONFIG_PATH.open("rb") as config_file:
        return tomllib.load(config_file)


def _parse_published(value: str) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            parsed = None
    if parsed is None:
        match = re.search(
            r"(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})",
            text,
        )
        if match:
            try:
                parsed = dt.datetime(
                    int(match.group(1)),
                    int(match.group(2)),
                    int(match.group(3)),
                    tzinfo=dt.timezone.utc,
                )
            except ValueError:
                return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _freshness(
    published: str,
    *,
    query_needs_freshness: bool,
) -> tuple[float, str]:
    parsed = _parse_published(published)
    if parsed is None:
        return 1.0, "unknown"
    age_days = max(
        0.0,
        (dt.datetime.now(dt.timezone.utc) - parsed).total_seconds() / 86400,
    )
    config = _ranking_config()["freshness"]
    if age_days <= float(config["recent_days"]):
        tier, factor = "recent", float(config["recent_factor"])
    elif age_days <= float(config["normal_days"]):
        tier, factor = "normal", float(config["normal_factor"])
    elif age_days <= float(config["old_days"]):
        tier, factor = "normal", float(config["old_factor"])
    elif age_days > float(config["stale_days"]):
        tier, factor = "stale", float(config["stale_factor"])
    else:
        tier, factor = "normal", 1.0
    return (factor if query_needs_freshness else 1.0), tier


def _host_matches(hostname: str, suffix: str) -> bool:
    normalized = suffix.casefold().lstrip(".")
    return hostname == normalized or hostname.endswith("." + normalized)


def _authority(url: str) -> tuple[float, str]:
    hostname = (urllib.parse.urlsplit(url).hostname or "").casefold()
    config = _ranking_config()["authority"]
    tiers = (
        ("low", 0.60, config.get("low_quality", [])),
        ("official", 1.30, config.get("official", [])),
        ("trusted", 1.15, config.get("trusted", [])),
        ("community", 1.00, config.get("community", [])),
    )
    for tier, factor, suffixes in tiers:
        if any(_host_matches(hostname, str(suffix)) for suffix in suffixes):
            return factor, tier
    return 1.0, "neutral"


def _domain_name(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _limit_domains(
    ranked: list[dict],
    max_results: int,
    query: str,
) -> list[dict]:
    if "site:" in query.casefold() or len(
        {_domain_name(item["url"]) for item in ranked}
    ) <= 1:
        return ranked[:max_results]
    limit = int(_ranking_config()["ranking"]["max_results_per_domain"])
    selected: list[dict] = []
    overflow: list[dict] = []
    counts: dict[str, int] = {}
    for item in ranked:
        domain = _domain_name(item["url"])
        if counts.get(domain, 0) < limit:
            selected.append(item)
            counts[domain] = counts.get(domain, 0) + 1
        else:
            overflow.append(item)
        if len(selected) >= max_results:
            return selected
    if len(selected) < max_results:
        selected.extend(overflow[: max_results - len(selected)])
    return selected


def _ensure_provider_coverage(
    ranked: list[dict],
    selected: list[dict],
    *,
    max_results: int,
    provider_order: dict[str, int],
    sort_key: Callable[[dict], tuple],
) -> list[dict]:
    selected = list(selected)
    for provider in provider_order:
        if any(provider in item.get("sources", []) for item in selected):
            continue
        best = next(
            (
                item
                for item in ranked
                if provider in item.get("sources", [])
            ),
            None,
        )
        if best is None:
            continue
        if len(selected) < max_results:
            selected.append(best)
            continue
        replacement = next(
            (
                index
                for index in range(len(selected) - 1, -1, -1)
                if len(selected[index].get("sources", [])) == 1
            ),
            None,
        )
        if replacement is not None:
            selected[replacement] = best
    unique: dict[str, dict] = {}
    for item in selected:
        unique.setdefault(str(item["url"]), item)
    return sorted(unique.values(), key=sort_key)[:max_results]


class SearchResults(list[dict]):
    """List-compatible results with per-provider diagnostics."""

    def __init__(
        self,
        values: list[dict],
        provider_status: dict[str, dict],
    ) -> None:
        super().__init__(values)
        self.provider_status = provider_status


class _DescriptionTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


SearchFetcher = Callable[[str, int], list[dict]]


def _validate_arguments(query: str, max_results: int) -> None:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    if isinstance(max_results, bool) or not isinstance(max_results, int):
        raise ValueError("max_results must be an integer")
    if max_results < 1:
        raise ValueError("max_results must be positive")


def _normalize_text(value: str) -> str:
    return " ".join(value.split())


def _normalize_result_url(value: str) -> str:
    """Normalize search URLs for dedupe without dropping meaningful params."""
    candidate = html.unescape(value.strip())
    if not candidate:
        return ""
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""

    if ":" in hostname:
        host = f"[{hostname}]"
    else:
        host = hostname
    default_port = 80 if scheme == "http" else 443
    netloc = host if port in {None, default_port} else f"{host}:{port}"

    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query_pairs = [
        (name, value)
        for name, value in urllib.parse.parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if not name.casefold().startswith("utm_")
        and name.casefold() not in _TRACKING_QUERY_KEYS
    ]
    query = urllib.parse.urlencode(query_pairs, doseq=True)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def _strip_html(value: str) -> str:
    parser = _DescriptionTextExtractor()
    parser.feed(value)
    parser.close()
    text = _normalize_text("".join(parser.parts))
    return text[:SNIPPET_LIMIT]


def _search_bing_once(query: str, max_results: int) -> list[dict]:
    url = (
        f"{BING_RSS_ENDPOINT}?q={urllib.parse.quote_plus(query)}"
        "&format=rss"
    )
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(
        request,
        timeout=BING_REQUEST_TIMEOUT_SECONDS,
    ) as response:
        raw = response.read()

    root = ET.fromstring(raw)
    results: list[dict] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = _normalize_result_url(item.findtext("link") or "")
        if not title or not link:
            continue
        description = item.findtext("description") or ""
        published = (item.findtext("pubDate") or "").strip()
        results.append(
            {
                "title": title,
                "url": link,
                "snippet": _strip_html(description),
                "published": published,
                "source": "bing",
            }
        )
        if len(results) >= max_results:
            break
    return results


def _tavily_enabled() -> tuple[bool, str]:
    if not _env_enabled("TAVILY_ENABLED", default=True):
        return False, "disabled_by_config"
    if not os.getenv("TAVILY_API_KEY", "").strip():
        return False, "missing_api_key"
    return True, ""


def _deepseek_enabled() -> tuple[bool, str]:
    if not _env_enabled("DEEPSEEK_SEARCH_ENABLED", default=True):
        return False, "disabled_by_config"
    if not os.getenv("DEEPSEEK_API_KEY", "").strip():
        return False, "missing_api_key"
    return True, ""


def _firecrawl_enabled() -> tuple[bool, str]:
    status = firecrawl_search_status()
    if status["enabled"]:
        return True, ""
    return False, str(
        status.get("error_type") or status.get("reason") or "disabled"
    )


def _firecrawl_search_error(
    message: str,
    *,
    config: Any,
    max_chars: int | None = 500,
) -> str:
    return redact_sensitive_text(
        message,
        secrets=firecrawl_runtime_secrets(config),
        max_chars=max_chars,
    )


def _firecrawl_http_error(
    error: urllib.error.HTTPError,
    *,
    config: Any,
) -> SearchBackendRequestError:
    status = error.code
    try:
        error.close()
    except Exception:
        pass
    if status in {401, 403}:
        return SearchBackendRequestError(
            _firecrawl_search_error(
                "Firecrawl 搜索认证失败，请检查 FIRECRAWL_API_KEY",
                config=config,
            ),
            retryable=False,
            error_type="auth",
        )
    if status == 402:
        return SearchBackendRequestError(
            "Firecrawl 搜索额度或余额不足（HTTP 402）",
            retryable=False,
            error_type="quota",
        )
    if status in {400, 404, 413, 422}:
        return SearchBackendRequestError(
            f"Firecrawl 搜索请求参数错误（HTTP {status}）",
            retryable=False,
            error_type="request",
        )
    if status == 408:
        return SearchBackendRequestError(
            "Firecrawl 搜索请求超时（HTTP 408）",
            retryable=False,
            error_type="timeout",
        )
    if status == 429:
        return SearchBackendRequestError(
            "Firecrawl 搜索请求频率受限（HTTP 429）",
            retryable=True,
            error_type="rate_limited",
        )
    return SearchBackendRequestError(
        f"Firecrawl 搜索请求失败（HTTP {status}）",
        retryable=status >= 500,
        error_type="server" if status >= 500 else "http",
    )


def _search_firecrawl_once(query: str, max_results: int) -> list[dict]:
    config = current_firecrawl_config()
    api_key = config.api_key.strip()
    if not api_key:
        raise SearchBackendRequestError(
            "Firecrawl API Key 未配置",
            retryable=False,
            error_type="auth",
        )

    request_payload = json.dumps(
        {
            "query": query,
            "limit": max_results,
            "sources": ["web"],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        FIRECRAWL_SEARCH_ENDPOINT,
        data=request_payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=FIRECRAWL_SEARCH_TIMEOUT_SECONDS,
        ) as response:
            raw = response.read(FIRECRAWL_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise _firecrawl_http_error(error, config=config) from error
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        is_timeout = _is_timeout_error(error)
        raise SearchBackendRequestError(
            _firecrawl_search_error(
                f"Firecrawl 搜索网络请求失败：{error}",
                config=config,
            ),
            retryable=not is_timeout,
            error_type="timeout" if is_timeout else "network",
        ) from error
    if len(raw) > FIRECRAWL_MAX_RESPONSE_BYTES:
        raise SearchBackendRequestError(
            "Firecrawl 搜索响应超过大小上限",
            retryable=False,
            error_type="parse",
        )

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SearchBackendRequestError(
            "Firecrawl 搜索返回了无效 JSON",
            retryable=False,
            error_type="parse",
        ) from error
    if not isinstance(payload, dict):
        raise SearchBackendRequestError(
            "Firecrawl 搜索返回了非 JSON 对象",
            retryable=False,
            error_type="parse",
        )
    if payload.get("success") is False:
        detail = (
            payload.get("error")
            or payload.get("message")
            or "未提供错误详情"
        )
        raise SearchBackendRequestError(
            _firecrawl_search_error(
                f"Firecrawl 搜索失败：{detail}",
                config=config,
                max_chars=300,
            ),
            retryable=False,
            error_type="server",
        )
    data = payload.get("data")
    raw_results: Any = None
    if isinstance(data, list):
        raw_results = data
    elif isinstance(data, Mapping):
        if isinstance(data.get("web"), list):
            raw_results = data["web"]
        elif isinstance(data.get("results"), list):
            raw_results = data["results"]
    if not isinstance(raw_results, list):
        raise SearchBackendRequestError(
            "Firecrawl 搜索响应缺少结果数组",
            retryable=False,
            error_type="parse",
        )

    results: list[dict] = []
    for item in raw_results:
        if not isinstance(item, Mapping):
            continue
        title = item.get("title")
        url = _normalize_result_url(str(item.get("url") or ""))
        if not isinstance(title, str) or not title.strip() or not url:
            continue
        raw_description = (
            item.get("description")
            or item.get("snippet")
            or item.get("content")
            or ""
        )
        snippet = _normalize_text(_strip_html(str(raw_description)))
        published = (
            item.get("published")
            or item.get("publishedDate")
            or item.get("date")
            or ""
        )
        results.append(
            {
                "title": title.strip(),
                "url": url,
                "snippet": snippet[:SNIPPET_LIMIT],
                "published": str(published) if published else "",
                "source": "firecrawl",
            }
        )
        if len(results) >= max_results:
            break
    return results


def _tavily_http_error(error: urllib.error.HTTPError) -> SearchBackendRequestError:
    status = error.code
    try:
        error.close()
    except Exception:
        pass
    if status in {401, 403}:
        return SearchBackendRequestError(
            "Tavily 认证失败，请检查 TAVILY_API_KEY",
            retryable=False,
            error_type="auth",
        )
    if status in {432, 433}:
        return SearchBackendRequestError(
            f"Tavily 额度已用尽（HTTP {status}）",
            retryable=False,
            error_type="quota",
        )
    if status in {400, 422}:
        return SearchBackendRequestError(
            f"Tavily 请求参数错误（HTTP {status}）",
            retryable=False,
            error_type="request",
        )
    if status == 429:
        return SearchBackendRequestError(
            "Tavily 请求频率受限（HTTP 429）",
            retryable=True,
            error_type="rate_limited",
        )
    return SearchBackendRequestError(
        f"Tavily 请求失败（HTTP {status}）",
        retryable=False,
        error_type="server" if status >= 500 else "http",
    )


def _search_tavily_once(query: str, max_results: int) -> list[dict]:
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise SearchBackendRequestError(
            "Tavily API Key 未配置",
            retryable=False,
        )

    request_payload = json.dumps(
        {
            "query": query,
            "search_depth": "basic",
            "max_results": max_results,
            "include_answer": False,
            "include_raw_content": False,
            "include_published_date": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        TAVILY_SEARCH_ENDPOINT,
        data=request_payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=TAVILY_REQUEST_TIMEOUT_SECONDS,
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        raise _tavily_http_error(error) from error
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        error_type = "timeout" if _is_timeout_error(error) else "network"
        raise SearchBackendRequestError(
            f"Tavily 网络请求失败：{error}",
            retryable=True,
            error_type=error_type,
        ) from error

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SearchBackendRequestError(
            "Tavily 返回了无效 JSON",
            retryable=False,
            error_type="parse",
        ) from error
    raw_results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_results, list):
        raise SearchBackendRequestError(
            "Tavily 响应缺少 results 数组",
            retryable=False,
            error_type="parse",
        )

    results: list[dict] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = _normalize_result_url(str(item.get("url") or ""))
        if not isinstance(title, str) or not title.strip() or not url:
            continue
        snippet = _normalize_text(str(item.get("content") or ""))
        published = item.get("published_date")
        score_value = item.get("score")
        score = (
            float(score_value)
            if isinstance(score_value, (int, float))
            and not isinstance(score_value, bool)
            else None
        )
        result: dict = {
            "title": title.strip(),
            "url": url,
            "snippet": snippet[:SNIPPET_LIMIT],
            "published": str(published) if published else "",
            "source": "tavily",
        }
        if score is not None:
            result["score"] = score
        results.append(result)
        if len(results) >= max_results:
            break
    return results


def _deepseek_http_error(
    error: urllib.error.HTTPError,
) -> SearchBackendRequestError:
    status = error.code
    try:
        error.close()
    except Exception:
        pass
    if status == 401:
        return SearchBackendRequestError(
            "DeepSeek Search 认证失败，请检查 DEEPSEEK_API_KEY",
            retryable=False,
            error_type="auth",
        )
    if status == 402:
        return SearchBackendRequestError(
            "DeepSeek Search 账户余额不足（HTTP 402）",
            retryable=False,
            error_type="quota",
        )
    if status in {400, 403, 404, 413}:
        return SearchBackendRequestError(
            f"DeepSeek Search 请求失败（HTTP {status}）",
            retryable=False,
            error_type="request",
        )
    if status == 408:
        return SearchBackendRequestError(
            "DeepSeek Search 读取请求超时（HTTP 408）",
            retryable=True,
            error_type="timeout",
        )
    if status == 429:
        return SearchBackendRequestError(
            "DeepSeek Search 请求频率受限（HTTP 429）",
            retryable=True,
            error_type="rate_limited",
        )
    return SearchBackendRequestError(
        f"DeepSeek Search 请求失败（HTTP {status}）",
        retryable=status >= 500,
        error_type="server" if status >= 500 else "http",
    )


def _search_deepseek_once(query: str, max_results: int) -> list[dict]:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise SearchBackendRequestError(
            "DeepSeek Search API Key 未配置",
            retryable=False,
            error_type="auth",
        )

    request_payload = json.dumps(
        {
            "query": query,
            "count": max_results,
            "need_content": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        DEEPSEEK_SEARCH_ENDPOINT,
        data=request_payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=DEEPSEEK_REQUEST_TIMEOUT_SECONDS,
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        raise _deepseek_http_error(error) from error
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        error_type = "timeout" if _is_timeout_error(error) else "network"
        raise SearchBackendRequestError(
            f"DeepSeek Search 网络请求失败：{error}",
            retryable=True,
            error_type=error_type,
        ) from error

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SearchBackendRequestError(
            "DeepSeek Search 返回了无效 JSON",
            retryable=False,
            error_type="parse",
        ) from error
    raw_results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_results, list):
        raise SearchBackendRequestError(
            "DeepSeek Search 响应缺少 results 数组",
            retryable=False,
            error_type="parse",
        )

    results: list[dict] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = _normalize_result_url(str(item.get("url") or ""))
        if not isinstance(title, str) or not title.strip() or not url:
            continue
        snippet = _normalize_text(str(item.get("snippet") or ""))
        if not snippet:
            snippet = _normalize_text(str(item.get("summary") or ""))
        published = item.get("date")
        result: dict = {
            "title": title.strip(),
            "url": url,
            "snippet": snippet[:SNIPPET_LIMIT],
            "published": str(published) if published else "",
            "source": "deepseek",
        }
        rerank_score = item.get("rerank_score")
        if isinstance(rerank_score, (int, float)) and not isinstance(
            rerank_score, bool
        ):
            result["rerank_score"] = float(rerank_score)
        authority = item.get("authority")
        if isinstance(authority, int) and not isinstance(authority, bool):
            result["authority"] = authority
        site_name = item.get("site_name")
        if isinstance(site_name, str) and site_name.strip():
            result["site_name"] = site_name.strip()
        results.append(result)

    # Provider-local ordering only; these scores are never compared with
    # Tavily or Bing scores during fusion.
    results.sort(
        key=lambda result: float(result.get("rerank_score", -1.0)),
        reverse=True,
    )
    return results[:max_results]


def _search_backend(
    name: str,
    fetcher: SearchFetcher,
    query: str,
    max_results: int,
) -> tuple[list[dict], str, str]:
    last_error = ""
    last_error_type = "error"
    for attempt in range(MAX_RETRIES + 1):
        try:
            return fetcher(query, max_results), "", ""
        except Exception as error:
            last_error = f"{type(error).__name__}: {error}"
            last_error_type = str(getattr(error, "error_type", "error"))
            retryable = getattr(error, "retryable", True)
            if not retryable or attempt >= MAX_RETRIES:
                break
            time.sleep(RETRY_DELAY_SECONDS)
    return [], f"{name}: {last_error}", last_error_type


def _search_web_fused(
    query: str,
    max_results: int,
) -> tuple[SearchResults, str]:
    provider_status: dict[str, dict] = {}
    backends: list[tuple[str, SearchFetcher]] = []
    labels = {
        "tavily": "Tavily",
        "deepseek": "DeepSeek",
        "bing": "Bing",
        "firecrawl": "Firecrawl",
    }

    def mark_disabled(name: str, reason: str) -> None:
        provider_status[name] = {
            "label": labels[name],
            "status": "disabled",
            "count": 0,
            "error": reason,
            "error_type": reason,
        }

    tavily_enabled, tavily_reason = _tavily_enabled()
    if tavily_enabled:
        backends.append(("tavily", _search_tavily_once))
    else:
        mark_disabled("tavily", tavily_reason)

    deepseek_enabled, deepseek_reason = _deepseek_enabled()
    if deepseek_enabled:
        backends.append(("deepseek", _search_deepseek_once))
    else:
        mark_disabled("deepseek", deepseek_reason)

    backends.append(("bing", _search_bing_once))

    firecrawl_enabled, firecrawl_reason = _firecrawl_enabled()
    if firecrawl_enabled:
        backends.append(("firecrawl", _search_firecrawl_once))
    else:
        mark_disabled("firecrawl", firecrawl_reason)

    outcomes: dict[str, tuple[list[dict], str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(backends),
        thread_name_prefix="tuneagent-search",
    ) as executor:
        futures = {}
        for name, fetcher in backends:
            context = contextvars.copy_context()
            futures[
                executor.submit(
                    context.run,
                    _search_backend,
                    name,
                    fetcher,
                    query,
                    max_results,
                )
            ] = name
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            try:
                outcomes[name] = future.result()
            except Exception as error:
                outcomes[name] = (
                    [],
                    f"{name}: {type(error).__name__}: {error}",
                    "error",
                )

    backend_entries: list[tuple[str, list[dict], str]] = []
    errors: list[str] = []
    any_backend_succeeded = False
    for name, _fetcher in backends:
        results, error, error_type = outcomes.get(
            name,
            ([], f"{name}: 未返回结果", "error"),
        )
        backend_entries.append((name, results, error))
        if error:
            errors.append(error)
            provider_status[name] = {
                "label": labels[name],
                "status": "error",
                "count": 0,
                "error": error,
                "error_type": error_type or "error",
            }
        else:
            any_backend_succeeded = True
            provider_status[name] = {
                "label": labels[name],
                "status": "success" if results else "empty",
                "count": len(results),
                "error": "",
                "error_type": "",
            }

    if not any_backend_succeeded:
        return SearchResults(
            [],
            provider_status,
        ), "; ".join(errors) if errors else "所有搜索后端均失败"

    ranking_config = _ranking_config()["ranking"]
    rrf_k = int(ranking_config["rrf_k"])
    provider_order = {
        name: index for index, (name, _results, _error) in enumerate(backend_entries)
    }
    by_normalized_url: dict[str, dict] = {}
    candidates: list[dict] = []
    query_needs_freshness = bool(_FRESHNESS_QUERY.search(query))

    def merged_result(name: str, rank: int, result: dict) -> dict | None:
        raw_url = result.get("url")
        normalized_url = _normalize_result_url(
            raw_url if isinstance(raw_url, str) else ""
        )
        title = result.get("title")
        if not normalized_url or not isinstance(title, str) or not title.strip():
            return None
        rank_score = 1.0 / (rrf_k + rank)
        existing = by_normalized_url.get(normalized_url)
        if existing is not None:
            if name not in existing["sources"]:
                existing["sources"].append(name)
            existing["provider_ranks"][name] = rank
            existing["_rank_score"] += rank_score
            existing["_source_count"] = len(existing["sources"])
            snippet = _normalize_text(str(result.get("snippet") or ""))
            if len(snippet) > len(existing.get("snippet") or ""):
                existing["snippet"] = snippet[:SNIPPET_LIMIT]
            published = str(result.get("published") or "")
            existing_date = _parse_published(existing.get("published", ""))
            new_date = _parse_published(published)
            if new_date is not None and (
                existing_date is None or new_date > existing_date
            ):
                existing["published"] = published
            return existing

        candidate = dict(result)
        candidate["url"] = normalized_url
        candidate["title"] = title.strip()
        candidate["source"] = name
        candidate["sources"] = [name]
        candidate["provider_ranks"] = {name: rank}
        candidate["_rank_score"] = rank_score
        candidate["_source_count"] = 1
        candidate["_provider_order"] = provider_order.get(name, 99)
        candidate["_best_rank"] = rank
        by_normalized_url[normalized_url] = candidate
        candidates.append(candidate)
        return candidate

    for name, results, _error in backend_entries:
        if name == "tavily":
            results = sorted(
                results,
                key=lambda item: float(item.get("score") or 0),
                reverse=True,
            )
        for rank, result in enumerate(results, start=1):
            merged_result(name, rank, result)

    def sort_key(item: dict) -> tuple:
        published = _parse_published(str(item.get("published") or ""))
        return (
            -float(item["fusion_score"]),
            -int(item["_source_count"]),
            -(published.timestamp() if published else 0.0),
            int(item["_provider_order"]),
            int(item["_best_rank"]),
            str(item["title"]).casefold(),
            str(item["url"]),
        )

    for item in candidates:
        freshness_factor, freshness_tier = _freshness(
            str(item.get("published") or ""),
            query_needs_freshness=query_needs_freshness,
        )
        authority_factor, authority_tier = _authority(str(item["url"]))
        item["fusion_score"] = round(
            float(item["_rank_score"])
            * freshness_factor
            * authority_factor,
            10,
        )
        item["freshness_tier"] = freshness_tier
        item["authority_tier"] = authority_tier

    ranked = sorted(candidates, key=sort_key)
    selected = _limit_domains(ranked, max_results, query)
    selected = _ensure_provider_coverage(
        ranked,
        selected,
        max_results=max_results,
        provider_order=provider_order,
        sort_key=sort_key,
    )
    for item in selected:
        for key in (
            "_rank_score",
            "_source_count",
            "_provider_order",
            "_best_rank",
        ):
            item.pop(key, None)
    return SearchResults(selected, provider_status), ""


def search_web(query: str, max_results: int = 5) -> list[dict]:
    results, _ = search_web_safe(query, max_results)
    return results


def search_web_safe(query: str, max_results: int = 5) -> tuple[list[dict], str]:
    try:
        _validate_arguments(query, max_results)
    except Exception as error:
        return [], f"{type(error).__name__}: {error}"

    return _search_web_fused(query.strip(), max_results)
