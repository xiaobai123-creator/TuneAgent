from __future__ import annotations

import html
import io
import json
import os
import unittest
import urllib.request
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from tuneagent.platforms.web_search import search_web_safe

TEST_DEEPSEEK_KEY = "test-only-deepseek-key"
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


def _deepseek_payload(items: list[dict]) -> bytes:
    return json.dumps({"results": items}, ensure_ascii=False).encode("utf-8")


def _tavily_payload(items: list[dict]) -> bytes:
    return json.dumps({"results": items}, ensure_ascii=False).encode("utf-8")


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
        deepseek: list[bytes | Exception],
        bing: bytes | Exception = b"<rss><channel></channel></rss>",
        tavily: list[bytes | Exception] | None = None,
    ) -> None:
        self.deepseek = list(deepseek)
        self.bing = bing
        self.tavily = list(tavily or [])
        self.deepseek_requests: list[urllib.request.Request] = []
        self.tavily_requests: list[urllib.request.Request] = []

    def urlopen(self, request, timeout):
        del timeout
        if "api.deepseek.com" in request.full_url:
            self.deepseek_requests.append(request)
            response = (
                self.deepseek.pop(0)
                if len(self.deepseek) > 1
                else self.deepseek[0]
            )
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(response)
        if "api.tavily.com" in request.full_url:
            self.tavily_requests.append(request)
            response = (
                self.tavily.pop(0)
                if len(self.tavily) > 1
                else self.tavily[0]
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
    query: str = "DeepSeek search",
    max_results: int = 5,
):
    values = {
        "DEEPSEEK_API_KEY": TEST_DEEPSEEK_KEY,
        "DEEPSEEK_SEARCH_ENABLED": "true",
        "TAVILY_ENABLED": "false",
        "TAVILY_API_KEY": "",
        "DUCKDUCKGO_ENABLED": "false",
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


class DeepSeekSearchTests(unittest.TestCase):
    def test_maps_fields_and_never_requests_full_content(self) -> None:
        payload = _deepseek_payload(
            [
                {
                    "title": "结果一",
                    "url": "https://example.com/one?utm_source=deepseek",
                    "snippet": "短摘要",
                    "summary": "长摘要不应覆盖已有的短摘要",
                    "date": "2026-06-01T00:00:00+00:00",
                    "rerank_score": 2.4,
                    "authority": 3,
                    "content": "这段正文不应出现在搜索结果中",
                },
                {
                    "title": "结果二",
                    "url": "https://example.com/two",
                    "snippet": "",
                    "summary": "仅有长摘要时使用 summary 作为 snippet",
                    "date": None,
                    "rerank_score": 1.2,
                    "authority": -1,
                },
            ]
        )
        mock = ProviderMock(deepseek=[payload])

        results, error = _run_search(mock, max_results=5)

        self.assertEqual(error, "")
        self.assertEqual([item["source"] for item in results], ["deepseek", "deepseek"])
        self.assertEqual(results[0]["snippet"], "短摘要")
        self.assertEqual(results[0]["published"], "2026-06-01T00:00:00+00:00")
        self.assertEqual(results[0]["rerank_score"], 2.4)
        self.assertEqual(results[0]["authority"], 3)
        self.assertNotIn("content", results[0])
        self.assertIn("summary", results[1]["snippet"])
        self.assertEqual(results[1]["published"], "")
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "success",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["count"],
            2,
        )

        request = mock.deepseek_requests[0]
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["query"], "DeepSeek search")
        self.assertEqual(body["count"], 5)
        self.assertIs(body["need_content"], False)
        self.assertNotIn("content", body)
        self.assertEqual(
            request.get_header("Authorization"),
            f"Bearer {TEST_DEEPSEEK_KEY}",
        )

    def test_empty_results_are_empty_not_error(self) -> None:
        mock = ProviderMock(deepseek=[_deepseek_payload([])])

        results, error = _run_search(mock)

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "empty",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["error_type"],
            "",
        )

    def test_auth_quota_and_request_errors_are_not_retried(self) -> None:
        cases = {
            401: "auth",
            402: "quota",
            403: "request",
        }
        for status, error_type in cases.items():
            with self.subTest(status=status):
                mock = ProviderMock(
                    deepseek=[
                        _http_error(
                            "https://api.deepseek.com/v1/tools/search",
                            status,
                        )
                    ],
                    bing=_rss_feed(
                        [
                            (
                                "Bing fallback",
                                "https://bing.example/fallback",
                                "Available",
                            )
                        ]
                    ),
                )
                results, error = _run_search(mock)

                self.assertEqual(error, "")
                self.assertEqual(results[0]["source"], "bing")
                self.assertEqual(len(mock.deepseek_requests), 1)
                self.assertEqual(
                    results.provider_status["deepseek"]["status"],
                    "error",
                )
                self.assertEqual(
                    results.provider_status["deepseek"]["error_type"],
                    error_type,
                )

    def test_rate_limit_is_retried_then_reports_rate_limited(self) -> None:
        rate_error = _http_error(
            "https://api.deepseek.com/v1/tools/search",
            429,
        )
        mock = ProviderMock(
            deepseek=[rate_error, rate_error],
            bing=_rss_feed(
                [
                    (
                        "Bing fallback",
                        "https://bing.example/fallback",
                        "Available",
                    )
                ]
            ),
        )

        results, error = _run_search(mock)

        self.assertEqual(error, "")
        self.assertEqual(len(mock.deepseek_requests), 2)
        self.assertEqual(results[0]["source"], "bing")
        self.assertEqual(
            results.provider_status["deepseek"]["error_type"],
            "rate_limited",
        )

    def test_timeout_and_network_errors_are_distinguished(self) -> None:
        for url_error, expected_type in (
            (URLError("timed out"), "timeout"),
            (URLError("network is unreachable"), "network"),
        ):
            with self.subTest(error_type=expected_type):
                mock = ProviderMock(
                    deepseek=[url_error, url_error],
                    bing=_rss_feed(
                        [
                            (
                                "Bing fallback",
                                "https://bing.example/fallback",
                                "Available",
                            )
                        ]
                    ),
                )
                results, error = _run_search(mock)

                self.assertEqual(error, "")
                self.assertEqual(len(mock.deepseek_requests), 2)
                self.assertEqual(
                    results.provider_status["deepseek"]["status"],
                    "error",
                )
                self.assertEqual(
                    results.provider_status["deepseek"]["error_type"],
                    expected_type,
                )

    def test_missing_key_is_disabled_without_request(self) -> None:
        mock = ProviderMock(deepseek=[])

        results, error = _run_search(
            mock,
            env={"DEEPSEEK_API_KEY": ""},
        )

        self.assertEqual(results, [])
        self.assertEqual(error, "")
        self.assertEqual(mock.deepseek_requests, [])
        self.assertEqual(
            results.provider_status["deepseek"],
            {
                "label": "DeepSeek",
                "status": "disabled",
                "count": 0,
                "error": "missing_api_key",
                "error_type": "missing_api_key",
            },
        )

    def test_config_false_disables_even_with_key(self) -> None:
        mock = ProviderMock(deepseek=[])

        results, error = _run_search(
            mock,
            env={"DEEPSEEK_SEARCH_ENABLED": "false"},
        )

        self.assertEqual(error, "")
        self.assertEqual(mock.deepseek_requests, [])
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "disabled",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["error_type"],
            "disabled_by_config",
        )

    def test_tavily_keeps_priority_and_sources_are_merged(self) -> None:
        mock = ProviderMock(
            deepseek=[
                _deepseek_payload(
                    [
                        {
                            "title": "DeepSeek shared",
                            "url": "https://example.com/shared",
                            "snippet": "DeepSeek snippet",
                            "rerank_score": 3.0,
                        },
                        {
                            "title": "DeepSeek unique",
                            "url": "https://deepseek.example/unique",
                            "snippet": "DeepSeek unique snippet",
                            "rerank_score": 2.5,
                        },
                    ]
                )
            ],
            tavily=[
                _tavily_payload(
                    [
                        {
                            "title": "Tavily shared",
                            "url": "https://example.com/shared",
                            "content": "Tavily snippet",
                            "score": 0.1,
                        }
                    ]
                )
            ],
        )

        results, error = _run_search(
            mock,
            env={
                "TAVILY_ENABLED": "true",
                "TAVILY_API_KEY": TEST_TAVILY_KEY,
            },
        )

        self.assertEqual(error, "")
        self.assertEqual(
            [item["url"] for item in results],
            [
                "https://example.com/shared",
                "https://deepseek.example/unique",
            ],
        )
        self.assertEqual(results[0]["source"], "tavily")
        self.assertEqual(
            results[0]["sources"],
            ["tavily", "deepseek"],
        )
        self.assertEqual(
            results.provider_status["tavily"]["status"],
            "success",
        )
        self.assertEqual(
            results.provider_status["deepseek"]["status"],
            "success",
        )


if __name__ == "__main__":
    unittest.main()
