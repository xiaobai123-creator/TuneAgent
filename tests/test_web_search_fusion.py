from __future__ import annotations

import datetime as dt
import html
import io
import json
import os
import unittest
import urllib.request
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from tuneagent.platforms.web_search import (
    _authority,
    _freshness,
    _limit_domains,
    search_web_safe,
)

TEST_TAVILY_KEY = "test-only-tavily-key"
TEST_DEEPSEEK_KEY = "test-only-deepseek-key"
TEST_FIRECRAWL_KEY = "fc-test-search-key"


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


def _tavily_payload(items: list[dict]) -> bytes:
    return json.dumps({"results": items}, ensure_ascii=False).encode("utf-8")


def _deepseek_payload(items: list[dict]) -> bytes:
    return json.dumps({"results": items}, ensure_ascii=False).encode("utf-8")


def _firecrawl_payload(
    items: list[dict],
    *,
    grouped: bool = True,
) -> bytes:
    data = {"web": items} if grouped else items
    return json.dumps(
        {"success": True, "data": data},
        ensure_ascii=False,
    ).encode("utf-8")


def _http_error(endpoint: str, status: int) -> HTTPError:
    return HTTPError(
        endpoint,
        status,
        "error",
        Message(),
        io.BytesIO(b"{}"),
    )


class ProviderMock:
    def __init__(
        self,
        *,
        bing: bytes | Exception = b"<rss><channel></channel></rss>",
        deepseek: list[bytes | Exception] | None = None,
        tavily: list[bytes | Exception] | None = None,
        firecrawl: list[bytes | Exception] | None = None,
    ) -> None:
        self.bing = bing
        self.deepseek = list(deepseek or [])
        self.tavily = list(tavily or [])
        self.firecrawl = list(firecrawl or [])
        self.requests: list[str] = []
        self.firecrawl_requests: list[urllib.request.Request] = []

    def urlopen(self, request, timeout):
        del timeout
        self.requests.append(request.full_url)
        if "api.tavily.com" in request.full_url:
            response = (
                self.tavily.pop(0)
                if len(self.tavily) > 1
                else self.tavily[0]
            )
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(response)
        if "api.deepseek.com" in request.full_url:
            response = (
                self.deepseek.pop(0)
                if len(self.deepseek) > 1
                else self.deepseek[0]
            )
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(response)
        if "api.firecrawl.dev" in request.full_url:
            self.firecrawl_requests.append(request)
            if not self.firecrawl:
                raise AssertionError("unexpected extra Firecrawl request")
            response = (
                self.firecrawl.pop(0)
                if len(self.firecrawl) > 1
                else self.firecrawl[0]
            )
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(response)
        if "cn.bing.com" in request.full_url:
            if isinstance(self.bing, Exception):
                raise self.bing
            return io.BytesIO(self.bing)
        raise AssertionError(f"unexpected URL: {request.full_url}")


def _run_search(
    mock: ProviderMock,
    *,
    env: dict[str, str] | None = None,
    query: str = "fusion",
    max_results: int = 5,
):
    values = {
        "TAVILY_ENABLED": "true",
        "TAVILY_API_KEY": TEST_TAVILY_KEY,
        "DEEPSEEK_SEARCH_ENABLED": "true",
        "DEEPSEEK_API_KEY": TEST_DEEPSEEK_KEY,
        "FIRECRAWL_API_KEY": "",
        "FIRECRAWL_SEARCH_ENABLED": "true",
    }
    if env:
        values.update(env)
    with (
        patch.dict(os.environ, values, clear=False),
        patch(
            "tuneagent.platforms.web_search.urllib.request.urlopen",
            side_effect=mock.urlopen,
        ),
        patch("tuneagent.platforms.web_search.time.sleep"),
    ):
        return search_web_safe(query, max_results)


class WebSearchFusionTests(unittest.TestCase):
    def test_fuses_three_providers_deduplicates_and_marks_sources(self) -> None:
        mock = ProviderMock(
            tavily=[
                _tavily_payload(
                    [
                        {
                            "title": "Tavily best",
                            "url": "https://tavily.example/best",
                            "content": "Best",
                            "score": 0.9,
                        },
                        {
                            "title": "Shared",
                            "url": "https://example.com/shared?utm_source=tavily",
                            "content": "Shared",
                            "score": 0.5,
                        },
                    ]
                )
            ],
            deepseek=[
                _deepseek_payload(
                    [
                        {
                            "title": "Shared",
                            "url": "https://example.com/shared",
                            "snippet": "Shared",
                            "rerank_score": 2.0,
                        },
                        {
                            "title": "DeepSeek only",
                            "url": "https://deepseek.example/only",
                            "snippet": "DeepSeek only",
                            "rerank_score": 1.5,
                        },
                    ]
                )
            ],
            bing=_rss_feed(
                [
                    (
                        "Shared",
                        "https://example.com/shared?utm_medium=bing",
                        "Shared",
                    ),
                    (
                        "Bing only",
                        "https://bing.example/only",
                        "Bing only",
                    ),
                ]
            ),
        )

        results, error = _run_search(mock, max_results=5)

        self.assertEqual(error, "")
        self.assertEqual(
            [item["url"] for item in results],
            [
                "https://example.com/shared",
                "https://tavily.example/best",
                "https://deepseek.example/only",
                "https://bing.example/only",
            ],
        )
        self.assertEqual(results[0]["source"], "tavily")
        self.assertEqual(
            results[0]["sources"],
            ["tavily", "deepseek", "bing"],
        )
        self.assertEqual(
            results[0]["provider_ranks"],
            {"tavily": 2, "deepseek": 1, "bing": 1},
        )
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "success",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "success",
        )
        self.assertEqual(
            results.provider_status["bing"]["status"],
            "success",
        )

    def test_single_backend_failure_degrades_without_error(self) -> None:
        mock = ProviderMock(
            tavily=[
                _http_error("https://api.tavily.com/search", 500)
            ],
            deepseek=[
                _http_error(
                    "https://api.deepseek.com/v1/tools/search",
                    401,
                )
            ],
            bing=_rss_feed(
                [
                    (
                        "Bing result",
                        "https://bing.example/result",
                        "Available",
                    )
                ]
            ),
        )

        results, error = _run_search(mock)

        self.assertEqual(error, "")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source"], "bing")
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "error",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["error_type"],
            "auth",
        )
        self.assertEqual(
            results.provider_status["bing"]["status"],
            "success",
        )

    def test_all_backend_failures_are_aggregated(self) -> None:
        mock = ProviderMock(
            tavily=[URLError("tavily down")],
            deepseek=[URLError("deepseek down")],
            bing=URLError("bing down"),
            firecrawl=[URLError("firecrawl down")],
        )

        results, error = _run_search(
            mock,
            env={"FIRECRAWL_API_KEY": TEST_FIRECRAWL_KEY},
        )

        self.assertEqual(results, [])
        self.assertIn("tavily", error)
        self.assertIn("deepseek", error)
        self.assertIn("bing", error)
        self.assertIn("firecrawl", error)
        self.assertEqual(
            set(results.provider_status),
            {"tavily", "deepseek", "bing", "firecrawl"},
        )

    def test_empty_results_are_success_not_error(self) -> None:
        mock = ProviderMock(
            tavily=[_tavily_payload([])],
            deepseek=[_deepseek_payload([])],
            bing=b"<rss><channel></channel></rss>",
            firecrawl=[_firecrawl_payload([])],
        )

        results, error = _run_search(
            mock,
            env={"FIRECRAWL_API_KEY": TEST_FIRECRAWL_KEY},
        )

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        for name in ("tavily", "deepseek", "bing", "firecrawl"):
            self.assertEqual(
                results.provider_status[name]["status"],
                "empty",
            )

    def test_missing_keys_mark_providers_disabled(self) -> None:
        mock = ProviderMock(bing=b"<rss><channel></channel></rss>")

        results, error = _run_search(
            mock,
            env={
                "TAVILY_API_KEY": "",
                "DEEPSEEK_API_KEY": "",
                "FIRECRAWL_API_KEY": "",
            },
        )

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertFalse(
            any(
                "api.tavily.com" in url
                or "api.deepseek.com" in url
                or "api.firecrawl.dev" in url
                for url in mock.requests
            )
        )
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["firecrawl"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "missing_api_key",
        )
        self.assertEqual(
            results.provider_status["bing"]["status"],
            "empty",
        )

    def test_provider_switches_accept_false(self) -> None:
        mock = ProviderMock(bing=b"<rss><channel></channel></rss>")

        results, error = _run_search(
            mock,
            env={
                "TAVILY_ENABLED": "false",
                "DEEPSEEK_SEARCH_ENABLED": "false",
                "FIRECRAWL_API_KEY": TEST_FIRECRAWL_KEY,
                "FIRECRAWL_SEARCH_ENABLED": "false",
            },
        )

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["firecrawl"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "disabled_by_config",
        )

    def test_full_tavily_results_do_not_starve_deepseek(self) -> None:
        tavily_items = [
            {
                "title": f"Tavily {index}",
                "url": f"https://tavily-{index}.example/page",
                "content": f"Tavily {index}",
                "score": 1.0 - index / 10,
            }
            for index in range(1, 6)
        ]
        mock = ProviderMock(
            tavily=[_tavily_payload(tavily_items)],
            deepseek=[
                _deepseek_payload(
                    [
                        {
                            "title": "DeepSeek only",
                            "url": "https://deepseek.example/only",
                            "snippet": "DeepSeek only",
                            "rerank_score": 2.0,
                        }
                    ]
                )
            ],
        )

        results, error = _run_search(mock, max_results=5)

        self.assertEqual(error, "")
        self.assertEqual(len(results), 5)
        self.assertTrue(
            any("deepseek" in item["sources"] for item in results)
        )

    def test_same_mock_input_is_deterministic(self) -> None:
        mock = ProviderMock(
            tavily=[
                _tavily_payload(
                    [
                        {
                            "title": "T1",
                            "url": "https://a.example/1",
                            "content": "T1",
                            "score": 0.8,
                        },
                        {
                            "title": "T2",
                            "url": "https://b.example/2",
                            "content": "T2",
                            "score": 0.7,
                        },
                    ]
                )
            ],
            deepseek=[
                _deepseek_payload(
                    [
                        {
                            "title": "D1",
                            "url": "https://d.example/1",
                            "snippet": "D1",
                            "rerank_score": 2.0,
                        }
                    ]
                )
            ],
            bing=_rss_feed(
                [("B1", "https://c.example/1", "B1")]
            ),
        )

        first, first_error = _run_search(mock, max_results=5)
        second, second_error = _run_search(mock, max_results=5)

        self.assertEqual(first_error, "")
        self.assertEqual(second_error, "")
        self.assertEqual(first, second)
        self.assertEqual(
            [item["provider_ranks"] for item in first],
            [item["provider_ranks"] for item in second],
        )

    def test_freshness_and_authority_rules(self) -> None:
        recent_date = (
            dt.datetime.now(dt.timezone.utc).date()
            - dt.timedelta(days=1)
        ).isoformat()
        recent_factor, recent_tier = _freshness(
            recent_date,
            query_needs_freshness=True,
        )
        neutral_factor, unknown_tier = _freshness(
            "",
            query_needs_freshness=True,
        )
        official_factor, official_tier = _authority(
            "https://www.gov.cn/zhengce/example"
        )
        unknown_factor, unknown_authority = _authority(
            "https://unknown.example/page"
        )

        self.assertEqual((recent_factor, recent_tier), (1.35, "recent"))
        self.assertEqual((neutral_factor, unknown_tier), (1.0, "unknown"))
        self.assertEqual((official_factor, official_tier), (1.30, "official"))
        self.assertEqual(
            (unknown_factor, unknown_authority),
            (1.0, "neutral"),
        )

    def test_domain_limit_is_soft_and_site_query_is_exempt(self) -> None:
        ranked = [
            {
                "url": f"https://github.com/org/repo-{index}",
                "fusion_score": 1.0 - index / 100,
            }
            for index in range(5)
        ]
        mixed = [
            *ranked[:3],
            {
                "url": "https://other.example/a",
                "fusion_score": 0.8,
            },
            {
                "url": "https://third.example/b",
                "fusion_score": 0.7,
            },
            {
                "url": "https://fourth.example/c",
                "fusion_score": 0.6,
            },
            {
                "url": "https://fifth.example/d",
                "fusion_score": 0.5,
            },
        ]

        limited = _limit_domains(mixed, 5, "查询")
        single_domain = _limit_domains(ranked, 5, "查询")
        site_query = _limit_domains(mixed, 5, "site:github.com repo")

        self.assertEqual(
            sum("github.com" in item["url"] for item in limited),
            2,
        )
        self.assertEqual(len(single_domain), 5)
        self.assertEqual(site_query, mixed[:5])


    def test_firecrawl_joins_fusion_without_scrape_or_cookies(self) -> None:
        cookie = "SUB=weibo-cookie-secret-123"
        mock = ProviderMock(
            bing=_rss_feed(
                [
                    (
                        "Shared",
                        "https://example.com/shared",
                        "Shared",
                    )
                ]
            ),
            firecrawl=[
                _firecrawl_payload(
                    [
                        {
                            "title": "Shared",
                            "url": (
                                "https://example.com/shared"
                                "?utm_source=firecrawl"
                            ),
                            "description": "<b>Shared</b> description",
                        },
                        {
                            "title": "Firecrawl only",
                            "url": "https://firecrawl.example/only",
                            "description": "Firecrawl snippet",
                            "date": "2026-12-20",
                        },
                    ]
                )
            ],
        )

        results, error = _run_search(
            mock,
            env={
                "TAVILY_ENABLED": "false",
                "TAVILY_API_KEY": "",
                "DEEPSEEK_SEARCH_ENABLED": "false",
                "DEEPSEEK_API_KEY": "",
                "FIRECRAWL_API_KEY": TEST_FIRECRAWL_KEY,
                "FIRECRAWL_SEARCH_ENABLED": "true",
                "WEIBO_COOKIE": cookie,
            },
            max_results=5,
        )

        self.assertEqual(error, "")
        self.assertEqual(len(results), 2)
        shared = next(
            item
            for item in results
            if item["url"] == "https://example.com/shared"
        )
        self.assertEqual(shared["sources"], ["bing", "firecrawl"])
        self.assertEqual(
            shared["provider_ranks"],
            {"bing": 1, "firecrawl": 1},
        )
        firecrawl_only = next(
            item
            for item in results
            if item["url"] == "https://firecrawl.example/only"
        )
        self.assertEqual(firecrawl_only["source"], "firecrawl")
        self.assertEqual(firecrawl_only["snippet"], "Firecrawl snippet")
        self.assertEqual(firecrawl_only["published"], "2026-12-20")
        self.assertEqual(
            results.provider_status["firecrawl"]["status"],
            "success",
        )
        self.assertEqual(
            results.provider_status["firecrawl"]["label"],
            "Firecrawl",
        )

        request = mock.firecrawl_requests[0]
        headers = {
            str(key).lower(): str(value)
            for key, value in request.header_items()
        }
        self.assertEqual(
            headers["authorization"],
            f"Bearer {TEST_FIRECRAWL_KEY}",
        )
        self.assertNotIn("cookie", headers)
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(
            body,
            {
                "query": "fusion",
                "limit": 5,
                "sources": ["web"],
            },
        )
        serialized = json.dumps(body) + json.dumps(headers)
        self.assertNotIn(cookie, serialized)
        self.assertNotIn("scrapeOptions", serialized)

    def test_firecrawl_accepts_data_list_response(self) -> None:
        mock = ProviderMock(
            firecrawl=[
                _firecrawl_payload(
                    [
                        {
                            "title": "List result",
                            "url": "https://firecrawl.example/list",
                            "description": "List description",
                        }
                    ],
                    grouped=False,
                )
            ],
        )

        results, error = _run_search(
            mock,
            env={
                "TAVILY_ENABLED": "false",
                "DEEPSEEK_SEARCH_ENABLED": "false",
                "FIRECRAWL_API_KEY": TEST_FIRECRAWL_KEY,
            },
        )

        self.assertEqual(error, "")
        self.assertEqual([item["source"] for item in results], ["firecrawl"])
        self.assertEqual(
            results[0]["url"],
            "https://firecrawl.example/list",
        )

    def test_firecrawl_error_types_retry_and_redaction(self) -> None:
        secret_key = "fc-SECRET-FIRECRAWL-SEARCH-KEY"
        env = {
            "TAVILY_ENABLED": "false",
            "DEEPSEEK_SEARCH_ENABLED": "false",
            "FIRECRAWL_API_KEY": secret_key,
            "FIRECRAWL_SEARCH_ENABLED": "true",
        }

        auth_mock = ProviderMock(
            firecrawl=[
                _http_error(
                    "https://api.firecrawl.dev/v2/search",
                    401,
                )
            ]
        )
        results, error = _run_search(auth_mock, env=env)
        self.assertEqual(results, [])
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "auth",
        )
        self.assertEqual(len(auth_mock.firecrawl_requests), 1)
        self.assertNotIn(
            secret_key,
            results.provider_status["firecrawl"]["error"],
        )
        self.assertNotIn(secret_key, error)

        timeout_mock = ProviderMock(
            firecrawl=[TimeoutError("timed out")]
        )
        results, _error = _run_search(timeout_mock, env=env)
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "timeout",
        )
        self.assertEqual(len(timeout_mock.firecrawl_requests), 1)

        server_mock = ProviderMock(
            firecrawl=[
                _http_error(
                    "https://api.firecrawl.dev/v2/search",
                    500,
                )
            ]
        )
        results, _error = _run_search(server_mock, env=env)
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "server",
        )
        self.assertEqual(len(server_mock.firecrawl_requests), 2)

        parse_mock = ProviderMock(firecrawl=[b"not-json"])
        results, _error = _run_search(parse_mock, env=env)
        self.assertEqual(
            results.provider_status["firecrawl"]["error_type"],
            "parse",
        )
        self.assertEqual(len(parse_mock.firecrawl_requests), 1)

    def test_firecrawl_search_uses_runtime_context_in_worker(self) -> None:
        from tuneagent.platforms.firecrawl_fetch import (
            FirecrawlConfig,
            firecrawl_runtime_context,
        )

        runtime_key = "fc-RUNTIME-CONTEXT-KEY"
        config = FirecrawlConfig(
            api_key=runtime_key,
            fallback_enabled=False,
            search_enabled=True,
        )
        mock = ProviderMock(
            firecrawl=[
                _firecrawl_payload(
                    [
                        {
                            "title": "Runtime result",
                            "url": "https://firecrawl.example/runtime",
                            "description": "Runtime context",
                        }
                    ]
                )
            ],
        )
        values = {
            "TAVILY_ENABLED": "false",
            "DEEPSEEK_SEARCH_ENABLED": "false",
            "FIRECRAWL_API_KEY": "",
            "FIRECRAWL_SEARCH_ENABLED": "true",
        }
        with (
            patch.dict(os.environ, values, clear=False),
            firecrawl_runtime_context(config),
            patch(
                "tuneagent.platforms.web_search.urllib.request.urlopen",
                side_effect=mock.urlopen,
            ),
            patch("tuneagent.platforms.web_search.time.sleep"),
        ):
            results, error = search_web_safe("runtime", 5)

        self.assertEqual(error, "")
        self.assertEqual([item["source"] for item in results], ["firecrawl"])
        headers = {
            str(key).lower(): str(value)
            for key, value in mock.firecrawl_requests[0].header_items()
        }
        self.assertEqual(
            headers["authorization"],
            f"Bearer {runtime_key}",
        )


if __name__ == "__main__":
    unittest.main()
