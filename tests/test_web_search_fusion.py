from __future__ import annotations

import html
import io
import os
import unittest
import urllib.parse
from unittest.mock import patch
from urllib.error import URLError

from tuneagent.platforms.web_search import (
    BING_REQUEST_TIMEOUT_SECONDS,
    DUCKDUCKGO_REQUEST_TIMEOUT_SECONDS,
    search_web_safe,
)


def _rss_feed(items: list[tuple[str, str, str]]) -> bytes:
    encoded_items = []
    for title, url, description in items:
        encoded_items.append(
            "<item>"
            f"<title>{html.escape(title)}</title>"
            f"<link>{html.escape(url)}</link>"
            f"<description>{html.escape(description)}</description>"
            "<pubDate>Sat, 29 Nov 2026 08:00:00 GMT</pubDate>"
            "</item>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<rss version="2.0"><channel>'
        + "".join(encoded_items)
        + "</channel></rss>"
    ).encode()


def _duckduckgo_result(
    title: str,
    url: str,
    snippet: str,
) -> str:
    wrapped = "https://duckduckgo.com/l/?uddg=" + urllib.parse.quote(
        url,
        safe="",
    )
    return (
        '<div class="result">'
        '<h2 class="result__title">'
        f'<a rel="nofollow" class="result__a" href="{wrapped}">'
        f"{html.escape(title)}</a>"
        "</h2>"
        f'<a class="result__snippet" href="#">{html.escape(snippet)}</a>'
        "</div>"
    )


def _duckduckgo_page(results: list[tuple[str, str, str]]) -> bytes:
    return (
        "<!doctype html><html><body>"
        + "".join(_duckduckgo_result(*result) for result in results)
        + "</body></html>"
    ).encode()


def _mock_sources(
    bing: bytes | Exception,
    duckduckgo: bytes | Exception,
):
    calls: dict[str, float] = {}

    def fake_urlopen(request, timeout):
        if "cn.bing.com" in request.full_url:
            calls["bing"] = timeout
            if isinstance(bing, Exception):
                raise bing
            return io.BytesIO(bing)
        if "html.duckduckgo.com" in request.full_url:
            calls["duckduckgo"] = timeout
            if isinstance(duckduckgo, Exception):
                raise duckduckgo
            return io.BytesIO(duckduckgo)
        raise AssertionError(f"unexpected URL: {request.full_url}")

    return (
        patch(
            "tuneagent.platforms.web_search.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ),
        calls,
    )


def _search_env(**overrides: str):
    values = {
        "TAVILY_ENABLED": "false",
        "TAVILY_API_KEY": "",
        "DEEPSEEK_SEARCH_ENABLED": "false",
        "DEEPSEEK_API_KEY": "",
        "DUCKDUCKGO_ENABLED": "true",
    }
    values.update(overrides)
    return patch.dict(os.environ, values, clear=False)


class WebSearchFusionTests(unittest.TestCase):
    def test_fuses_backends_deduplicates_urls_and_marks_sources(self) -> None:
        bing = _rss_feed(
            [
                (
                    "Bing shared",
                    "https://example.com/shared",
                    "Bing shared snippet",
                ),
                (
                    "Bing only",
                    "https://example.com/bing-only",
                    "Bing only snippet",
                ),
            ]
        )
        duckduckgo = _duckduckgo_page(
            [
                (
                    "DDG shared",
                    "https://example.com/shared",
                    "DDG shared snippet",
                ),
                (
                    "DDG only",
                    "https://example.com/ddg-only",
                    "DDG only snippet",
                ),
            ]
        )
        source_patch, calls = _mock_sources(bing, duckduckgo)

        with _search_env(), source_patch:
            results, error = search_web_safe("融合搜索", max_results=10)

        self.assertEqual(error, "")
        self.assertEqual(
            [result["url"] for result in results],
            [
                "https://example.com/shared",
                "https://example.com/bing-only",
                "https://example.com/ddg-only",
            ],
        )
        self.assertEqual(
            [result["source"] for result in results],
            ["bing", "bing", "duckduckgo"],
        )
        self.assertEqual(results[0]["title"], "Bing shared")
        self.assertEqual(calls["bing"], BING_REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(
            calls["duckduckgo"],
            DUCKDUCKGO_REQUEST_TIMEOUT_SECONDS,
        )

    def test_single_backend_failure_degrades_without_error(self) -> None:
        duckduckgo = _duckduckgo_page(
            [
                (
                    "DDG result",
                    "https://example.com/ddg",
                    "Available result",
                )
            ]
        )
        source_patch, _ = _mock_sources(
            URLError("bing unavailable"),
            duckduckgo,
        )

        with _search_env(), source_patch, patch(
            "tuneagent.platforms.web_search.time.sleep"
        ):
            results, error = search_web_safe("降级搜索", max_results=5)

        self.assertEqual(error, "")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source"], "duckduckgo")
        self.assertEqual(results[0]["url"], "https://example.com/ddg")

    def test_all_backend_failures_are_returned(self) -> None:
        source_patch, _ = _mock_sources(
            URLError("bing unavailable"),
            URLError("duckduckgo unavailable"),
        )

        with _search_env(), source_patch, patch(
            "tuneagent.platforms.web_search.time.sleep"
        ):
            results, error = search_web_safe("全部失败", max_results=5)

        self.assertEqual(results, [])
        self.assertIn("bing", error)
        self.assertIn("duckduckgo", error)
        self.assertIn("bing unavailable", error)
        self.assertIn("duckduckgo unavailable", error)

    def test_empty_duckduckgo_page_is_success_not_error(self) -> None:
        source_patch, _ = _mock_sources(
            URLError("bing unavailable"),
            b"<html><body></body></html>",
        )

        with _search_env(), source_patch, patch(
            "tuneagent.platforms.web_search.time.sleep"
        ):
            results, error = search_web_safe("正常空结果", max_results=5)

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertEqual(
            results.provider_status["duckduckgo"]["status"],
            "empty",
        )
        self.assertEqual(
            results.provider_status["bing"]["status"],
            "error",
        )

    def test_duckduckgo_is_disabled_when_switch_is_false(self) -> None:
        bing = _rss_feed(
            [
                (
                    "Bing only",
                    "https://example.com/bing-only",
                    "Bing only snippet",
                )
            ]
        )
        duckduckgo = _duckduckgo_page(
            [
                (
                    "DDG should not run",
                    "https://example.com/ddg-only",
                    "DDG only snippet",
                )
            ]
        )
        source_patch, calls = _mock_sources(bing, duckduckgo)

        with _search_env(DUCKDUCKGO_ENABLED="false"), source_patch:
            results, error = search_web_safe("禁用 DDG", max_results=5)

        self.assertEqual(error, "")
        self.assertEqual([result["source"] for result in results], ["bing"])
        self.assertNotIn("duckduckgo", calls)
        self.assertEqual(
            results.provider_status["duckduckgo"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["duckduckgo"]["error_type"],
            "disabled_by_default",
        )

    def test_duckduckgo_true_reenables_the_backend(self) -> None:
        duckduckgo = _duckduckgo_page(
            [
                (
                    "DDG enabled",
                    "https://example.com/ddg-enabled",
                    "DDG enabled snippet",
                )
            ]
        )
        source_patch, calls = _mock_sources(
            b"<rss><channel></channel></rss>",
            duckduckgo,
        )

        with _search_env(DUCKDUCKGO_ENABLED="true"), source_patch:
            results, error = search_web_safe("启用 DDG", max_results=5)

        self.assertEqual(error, "")
        self.assertIn("duckduckgo", calls)
        self.assertEqual(
            results.provider_status["duckduckgo"]["status"],
            "success",
        )
        self.assertEqual(
            [result["source"] for result in results],
            ["duckduckgo"],
        )


if __name__ == "__main__":
    unittest.main()
