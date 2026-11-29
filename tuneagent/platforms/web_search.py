"""Search public web pages through fused RSS and HTML backends."""

from __future__ import annotations

import concurrent.futures
import html
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from html.parser import HTMLParser

BING_RSS_ENDPOINT = "https://cn.bing.com/search"
DUCKDUCKGO_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"
BING_REQUEST_TIMEOUT_SECONDS = 8
DUCKDUCKGO_REQUEST_TIMEOUT_SECONDS = 8
REQUEST_TIMEOUT_SECONDS = BING_REQUEST_TIMEOUT_SECONDS
MAX_RETRIES = 1
RETRY_DELAY_SECONDS = 0.5
SNIPPET_LIMIT = 200
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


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
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        if not link.startswith(("http://", "https://")):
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

    if not candidate.startswith(("http://", "https://")):
        return ""
    return candidate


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


def _search_backend(
    name: str,
    fetcher: SearchFetcher,
    query: str,
    max_results: int,
) -> tuple[list[dict], str]:
    last_error = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return fetcher(query, max_results), ""
        except Exception as error:
            last_error = f"{type(error).__name__}: {error}"
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY_SECONDS)
    return [], f"{name}: {last_error}"


def _search_web_fused(
    query: str,
    max_results: int,
) -> tuple[list[dict], str]:
    backends: tuple[tuple[str, SearchFetcher], ...] = (
        ("bing", _search_bing_once),
        ("duckduckgo", _search_duckduckgo_once),
    )
    outcomes: dict[str, tuple[list[dict], str]] = {}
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
                )

    backend_entries = [
        (
            name,
            *outcomes.get(name, ([], f"{name}: 未返回结果")),
        )
        for name, _ in backends
    ]
    merged: list[dict] = []
    seen_urls: set[str] = set()
    errors: list[str] = []
    any_backend_succeeded = False
    for _name, _results, error in backend_entries:
        if error:
            errors.append(error)
        else:
            any_backend_succeeded = True

    for index in range(max_results):
        for name, results, _error in backend_entries:
            if index >= len(results):
                continue
            result = results[index]
            raw_url = result.get("url")
            if not isinstance(raw_url, str) or not raw_url:
                continue
            if raw_url in seen_urls:
                continue
            seen_urls.add(raw_url)
            merged_result = dict(result)
            merged_result["source"] = name
            merged.append(merged_result)
            if len(merged) >= max_results:
                break
        if len(merged) >= max_results:
            break

    if not any_backend_succeeded:
        return [], "; ".join(errors) if errors else "所有搜索后端均失败"
    return merged, ""


def search_web(query: str, max_results: int = 5) -> list[dict]:
    results, _ = search_web_safe(query, max_results)
    return results


def search_web_safe(query: str, max_results: int = 5) -> tuple[list[dict], str]:
    try:
        _validate_arguments(query, max_results)
    except Exception as error:
        return [], f"{type(error).__name__}: {error}"

    return _search_web_fused(query.strip(), max_results)
