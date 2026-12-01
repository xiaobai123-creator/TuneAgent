"""Search public web pages through fused RSS and HTML backends."""

from __future__ import annotations

import concurrent.futures
import html
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from html.parser import HTMLParser

BING_RSS_ENDPOINT = "https://cn.bing.com/search"
DUCKDUCKGO_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"
TAVILY_SEARCH_ENDPOINT = "https://api.tavily.com/search"
DEEPSEEK_SEARCH_ENDPOINT = "https://api.deepseek.com/v1/tools/search"
BING_REQUEST_TIMEOUT_SECONDS = 8
DUCKDUCKGO_REQUEST_TIMEOUT_SECONDS = 8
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


class _DuckDuckGoHTMLParser(HTMLParser):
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

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._capture_kind = ""
        self._capture_parts: list[str] = []
        self._capture_depth = 0

    def _finish_capture(self) -> None:
        if self._current is not None and self._capture_kind:
            value = _normalize_text("".join(self._capture_parts))
            if self._capture_kind == "snippet":
                value = value[:SNIPPET_LIMIT]
            self._current[self._capture_kind] = value
        self._capture_kind = ""
        self._capture_parts = []
        self._capture_depth = 0

    def _start_capture(self, kind: str) -> None:
        self._capture_kind = kind
        self._capture_parts = []
        self._capture_depth = 1

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "a" and "result__a" in classes:
            self._finish_capture()
            url = _normalize_duckduckgo_url(attributes.get("href") or "")
            if not url:
                self._current = None
                return
            self._current = {
                "title": "",
                "url": url,
                "snippet": "",
                "published": "",
                "source": "duckduckgo",
            }
            self.results.append(self._current)
            self._start_capture("title")
            return

        if (
            self._current is not None
            and "result__snippet" in classes
            and tag in {"a", "div", "span"}
        ):
            self._finish_capture()
            self._start_capture("snippet")
            return

        if self._capture_kind and tag not in self._VOID_TAGS:
            self._capture_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._capture_kind or tag in self._VOID_TAGS:
            return
        self._capture_depth -= 1
        if self._capture_depth <= 0:
            self._finish_capture()

    def handle_data(self, data: str) -> None:
        if self._capture_kind:
            self._capture_parts.append(data)

    def readable_results(self) -> list[dict[str, str]]:
        self._finish_capture()
        results: list[dict[str, str]] = []
        for item in self.results:
            title = _normalize_text(item.get("title", ""))
            url = item.get("url", "")
            if not title or not url:
                continue
            results.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": item.get("snippet", ""),
                    "published": "",
                    "source": "duckduckgo",
                }
            )
        return results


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


def _normalize_duckduckgo_url(value: str) -> str:
    candidate = html.unescape(value.strip())
    if not candidate:
        return ""
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    candidate = urllib.parse.urljoin(DUCKDUCKGO_HTML_ENDPOINT, candidate)

    parsed = urllib.parse.urlsplit(candidate)
    hostname = (parsed.hostname or "").lower()
    if hostname in {
        "duckduckgo.com",
        "www.duckduckgo.com",
        "html.duckduckgo.com",
    }:
        if not parsed.path.startswith("/l/"):
            return ""
        target = urllib.parse.parse_qs(parsed.query).get("uddg", [""])[0]
        candidate = target

    return _normalize_result_url(candidate)


def _search_duckduckgo_once(query: str, max_results: int) -> list[dict]:
    url = (
        f"{DUCKDUCKGO_HTML_ENDPOINT}?q="
        f"{urllib.parse.quote_plus(query)}"
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        },
    )
    with urllib.request.urlopen(
        request,
        timeout=DUCKDUCKGO_REQUEST_TIMEOUT_SECONDS,
    ) as response:
        raw = response.read()

    parser = _DuckDuckGoHTMLParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    return parser.readable_results()[:max_results]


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


def _duckduckgo_enabled() -> tuple[bool, str]:
    if not _env_enabled("DUCKDUCKGO_ENABLED", default=False):
        return False, "disabled_by_default"
    return True, ""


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
        "duckduckgo": "DuckDuckGo",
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

    duckduckgo_enabled, duckduckgo_reason = _duckduckgo_enabled()
    if duckduckgo_enabled:
        backends.append(("duckduckgo", _search_duckduckgo_once))
    else:
        mark_disabled("duckduckgo", duckduckgo_reason)

    outcomes: dict[str, tuple[list[dict], str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(backends),
        thread_name_prefix="tuneagent-search",
    ) as executor:
        futures = {
            executor.submit(
                _search_backend,
                name,
                fetcher,
                query,
                max_results,
            ): name
            for name, fetcher in backends
        }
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

    merged: list[dict] = []
    by_normalized_url: dict[str, dict] = {}

    def add_result(name: str, result: dict) -> None:
        raw_url = result.get("url")
        normalized_url = _normalize_result_url(
            raw_url if isinstance(raw_url, str) else ""
        )
        title = result.get("title")
        if not normalized_url or not isinstance(title, str) or not title.strip():
            return
        existing = by_normalized_url.get(normalized_url)
        if existing is not None:
            sources = existing.setdefault("sources", [existing["source"]])
            if name not in sources:
                sources.append(name)
            return
        merged_result = dict(result)
        merged_result["url"] = normalized_url
        merged_result["title"] = title.strip()
        merged_result["source"] = name
        merged_result["sources"] = [name]
        by_normalized_url[normalized_url] = merged_result
        merged.append(merged_result)

    tavily_results = next(
        (results for name, results, _error in backend_entries if name == "tavily"),
        [],
    )
    tavily_results = sorted(
        tavily_results,
        key=lambda result: (
            isinstance(result.get("score"), (int, float))
            and not isinstance(result.get("score"), bool),
            float(result.get("score") or 0),
        ),
        reverse=True,
    )
    for result in tavily_results:
        add_result("tavily", result)

    # DeepSeek results are already ordered by their own rerank_score during
    # parsing. Scores from different providers are never compared.
    deepseek_results = next(
        (
            results
            for name, results, _error in backend_entries
            if name == "deepseek"
        ),
        [],
    )
    for result in deepseek_results:
        add_result("deepseek", result)

    secondary_backends = [
        entry
        for entry in backend_entries
        if entry[0] not in {"tavily", "deepseek"}
    ]
    secondary_limit = max(
        (len(results) for _name, results, _error in secondary_backends),
        default=0,
    )
    for index in range(secondary_limit):
        for name, results, _error in secondary_backends:
            if index >= len(results):
                continue
            add_result(name, results[index])

    return SearchResults(merged[:max_results], provider_status), ""


def search_web(query: str, max_results: int = 5) -> list[dict]:
    results, _ = search_web_safe(query, max_results)
    return results


def search_web_safe(query: str, max_results: int = 5) -> tuple[list[dict], str]:
    try:
        _validate_arguments(query, max_results)
    except Exception as error:
        return [], f"{type(error).__name__}: {error}"

    return _search_web_fused(query.strip(), max_results)
