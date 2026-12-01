from __future__ import annotations

import html
import io
import json
import os
import unittest
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from tuneagent.platforms.web_search import search_web_safe

TEST_TAVILY_KEY = "test-only-tavily-key"


def _rss_feed(items: list[tuple[str, str, str]]) -> bytes:
    entries = "".join(
        "<item>"
        f"<title>{html.escape(title)}</title>"
        f"<link>{html.escape(url)}</link>"
        f"<description>{html.escape(snippet)}</description>"
        "</item>"
        for title, url, snippet in items
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f"<rss version=\"2.0\"><channel>{entries}</channel></rss>"
    ).encode()


def _duckduckgo_page(items: list[tuple[str, str, str]]) -> bytes:
    entries = []
    for title, url, snippet in items:
        wrapped = "https://duckduckgo.com/l/?uddg=" + urllib.parse.quote(
            url,
            safe="",
        )
        entries.append(
            f'<a class="result__a" href="{wrapped}">{title}</a>'
            f'<a class="result__snippet">{snippet}</a>'
        )
    return f"<html><body>{''.join(entries)}</body></html>".encode()


def _tavily_payload(items: list[dict]) -> bytes:
    return json.dumps(
        {"results": items},
        ensure_ascii=False,
    ).encode("utf-8")


def _http_error(status: int) -> HTTPError:
    return HTTPError(
        "https://api.tavily.com/search",
        status,
        "error",
        Message(),
        io.BytesIO(b"{}"),
    )


class SourceMock:
    def __init__(
        self,
        *,
        bing: bytes | Exception,
        duckduckgo: bytes | Exception,
        tavily: list[bytes | Exception],
    ) -> None:
        self.bing = bing
        self.duckduckgo = duckduckgo
        self.tavily = list(tavily)
        self.calls: list[str] = []
        self.tavily_requests: list[urllib.request.Request] = []

    def urlopen(self, request, timeout):
        del timeout
        self.calls.append(request.full_url)
        if "cn.bing.com" in request.full_url:
            if isinstance(self.bing, Exception):
                raise self.bing
            return io.BytesIO(self.bing)
        if "html.duckduckgo.com" in request.full_url:
            if isinstance(self.duckduckgo, Exception):
                raise self.duckduckgo
            return io.BytesIO(self.duckduckgo)
        if "api.tavily.com" in request.full_url:
            self.tavily_requests.append(request)
            if not self.tavily:
                raise AssertionError("unexpected extra Tavily request")
            response = (
                self.tavily.pop(0)
                if len(self.tavily) > 1
                else self.tavily[0]
            )
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(response)
        raise AssertionError(f"unexpected URL: {request.full_url}")


def _run_search(
    mock: SourceMock,
    *,
    env: dict[str, str],
    query: str = "Tavily fusion",
    max_results: int = 5,
):
    merged_env = {
        "DUCKDUCKGO_ENABLED": "true",
        "DEEPSEEK_SEARCH_ENABLED": "false",
        "DEEPSEEK_API_KEY": "",
    }
    merged_env.update(env)
    with (
        patch.dict(os.environ, merged_env, clear=False),
        patch(
            "tuneagent.platforms.web_search.urllib.request.urlopen",
            side_effect=mock.urlopen,
        ),
        patch("tuneagent.platforms.web_search.time.sleep"),
    ):
        return search_web_safe(query, max_results)


class TavilySearchTests(unittest.TestCase):
    def test_without_key_preserves_bing_and_duckduckgo_only(self) -> None:
        mock = SourceMock(
            bing=_rss_feed(
                [("Bing", "https://bing.example/result", "Bing snippet")]
            ),
            duckduckgo=_duckduckgo_page(
                [("DDG", "https://ddg.example/result", "DDG snippet")]
            ),
            tavily=[],
        )

        results, error = _run_search(
            mock,
            env={
                "TAVILY_API_KEY": "",
                "TAVILY_ENABLED": "true",
            },
        )

        self.assertEqual(error, "")
        self.assertEqual(
            {item["source"] for item in results},
            {"bing", "duckduckgo"},
        )
        self.assertEqual(mock.tavily_requests, [])
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "disabled",
        )

    def test_three_backends_tavily_priority_dedupe_and_limit(self) -> None:
        tavily = _tavily_payload(
            [
                {
                    "title": "Tavily shared",
                    "url": (
                        "https://Example.com/shared/"
                        "?utm_source=tavily&id=1"
                    ),
                    "content": "Tavily shared snippet",
                    "score": 0.3,
                    "published_date": "2026-11-29",
                },
                {
                    "title": "Tavily best",
                    "url": "https://tavily.example/best",
                    "content": "Best snippet",
                    "score": 0.9,
                },
            ]
        )
        bing = _rss_feed(
            [
                (
                    "Bing shared",
                    "https://example.com/shared?utm_medium=bing&id=1",
                    "Bing shared",
                ),
                ("Bing only", "https://bing.example/only", "Bing only"),
            ]
        )
        duckduckgo = _duckduckgo_page(
            [
                (
                    "DDG shared",
                    "https://example.com/shared?id=1&utm_campaign=ddg",
                    "DDG shared",
                ),
                ("DDG only", "https://ddg.example/only", "DDG only"),
            ]
        )
        mock = SourceMock(
            bing=bing,
            duckduckgo=duckduckgo,
            tavily=[tavily],
        )

        results, error = _run_search(
            mock,
            env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
            max_results=4,
        )

        self.assertEqual(error, "")
        self.assertEqual(
            [item["url"] for item in results],
            [
                "https://tavily.example/best",
                "https://example.com/shared?id=1",
                "https://bing.example/only",
                "https://ddg.example/only",
            ],
        )
        self.assertEqual(
            [item["source"] for item in results],
            ["tavily", "tavily", "bing", "duckduckgo"],
        )
        self.assertNotIn("utm_source", results[1]["url"])
        self.assertEqual(results[1]["sources"], ["tavily", "bing", "duckduckgo"])
        self.assertEqual(results[1]["score"], 0.3)
        self.assertNotIn("score", results[2])
        authorization = mock.tavily_requests[0].get_header("Authorization")
        self.assertEqual(authorization, f"Bearer {TEST_TAVILY_KEY}")

    def test_tavily_invalid_results_are_ignored(self) -> None:
        mock = SourceMock(
            bing=b"<rss><channel></channel></rss>",
            duckduckgo=b"<html></html>",
            tavily=[
                _tavily_payload(
                    [
                        {"title": "", "url": "https://missing-title.example"},
                        {"title": "Bad protocol", "url": "ftp://example.com"},
                        {
                            "title": "Valid",
                            "url": "https://valid.example/page",
                            "content": "Valid content",
                            "score": 0.7,
                        },
                    ]
                )
            ],
        )

        results, error = _run_search(
            mock,
            env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
        )

        self.assertEqual(error, "")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source"], "tavily")
        self.assertEqual(results[0]["url"], "https://valid.example/page")

    def test_auth_and_quota_errors_are_not_retried(self) -> None:
        for status in (400, 401, 432, 433):
            with self.subTest(status=status):
                mock = SourceMock(
                    bing=_rss_feed(
                        [
                            (
                                "Bing fallback",
                                "https://bing.example/fallback",
                                "Available",
                            )
                        ]
                    ),
                    duckduckgo=b"<html></html>",
                    tavily=[_http_error(status)],
                )

                results, error = _run_search(
                    mock,
                    env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
                )

                self.assertEqual(error, "")
                self.assertEqual(results[0]["source"], "bing")
                self.assertEqual(len(mock.tavily_requests), 1)
                self.assertEqual(
                    results.provider_status["tavily"]["status"],
                    "error",
                )

    def test_all_three_backend_failures_are_aggregated(self) -> None:
        mock = SourceMock(
            bing=URLError("bing down"),
            duckduckgo=URLError("ddg down"),
            tavily=[_http_error(401)],
        )
        results, error = _run_search(
            mock,
            env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
        )

        self.assertEqual(results, [])
        self.assertIn("tavily", error)
        self.assertIn("bing", error)
        self.assertIn("duckduckgo", error)
        self.assertEqual(
            set(results.provider_status),
            {"tavily", "deepseek", "bing", "duckduckgo"},
        )

    def test_429_and_timeout_use_bounded_retry(self) -> None:
        success = _tavily_payload(
            [
                {
                    "title": "Recovered",
                    "url": "https://tavily.example/recovered",
                    "content": "Recovered after 429",
                    "score": 1.0,
                }
            ]
        )
        mock = SourceMock(
            bing=b"<rss><channel></channel></rss>",
            duckduckgo=b"<html></html>",
            tavily=[_http_error(429), success],
        )
        results, error = _run_search(
            mock,
            env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
        )
        self.assertEqual(error, "")
        self.assertEqual(results[0]["source"], "tavily")
        self.assertEqual(len(mock.tavily_requests), 2)

        timeout_mock = SourceMock(
            bing=_rss_feed(
                [
                    (
                        "Bing fallback",
                        "https://bing.example/timeout-fallback",
                        "Available",
                    )
                ]
            ),
            duckduckgo=b"<html></html>",
            tavily=[URLError("timed out")],
        )
        results, error = _run_search(
            timeout_mock,
            env={"TAVILY_API_KEY": TEST_TAVILY_KEY},
        )
        self.assertEqual(error, "")
        self.assertEqual(results[0]["source"], "bing")
        self.assertEqual(len(timeout_mock.tavily_requests), 2)
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "error",
        )

    def test_tavily_can_be_disabled_without_calling_api(self) -> None:
        mock = SourceMock(
            bing=_rss_feed([]),
            duckduckgo=_duckduckgo_page([]),
            tavily=[],
        )
        results, error = _run_search(
            mock,
            env={
                "TAVILY_API_KEY": TEST_TAVILY_KEY,
                "TAVILY_ENABLED": "false",
            },
        )

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertEqual(mock.tavily_requests, [])
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "disabled",
        )


if __name__ == "__main__":
    unittest.main()
