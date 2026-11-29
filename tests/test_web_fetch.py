from __future__ import annotations

import io
import socket
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from tuneagent.agent.tool_executor import MusicToolExecutor, TOOL_DEFINITIONS
from tuneagent.platforms.web_fetch import (
    MAX_CONTENT_CHARS,
    MAX_REDIRECTS,
    MAX_RESPONSE_BYTES,
    _SafeRedirectHandler,
    fetch_web_safe,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "web_page_sample.html"


class FakeResponse:
    def __init__(
        self,
        payload: bytes,
        content_type: str = "text/html; charset=utf-8",
        *,
        status: int = 200,
        final_url: str = "https://example.com/article",
    ) -> None:
        self.payload = payload
        self.status = status
        self.final_url = final_url
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def read(self, size: int = -1) -> bytes:
        return self.payload[:size]

    def geturl(self) -> str:
        return self.final_url

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _getaddrinfo(address: str):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]


class WebFetchTests(unittest.TestCase):
    def test_extracts_title_and_visible_text_without_scripts(self) -> None:
        response = FakeResponse(FIXTURE_PATH.read_bytes())
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe(
                "https://example.com/article",
                max_chars=200,
            )

        self.assertEqual(error, "")
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["title"], "TuneAgent & 网页正文测试")
        self.assertIn("web_fetch", result["content"])
        self.assertIn("最终回答必须保留来源", result["content"])
        self.assertNotIn("window.secret", result["content"])
        self.assertNotIn("脚本不可用时的提示", result["content"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["final_url"], "https://example.com/article")

    def test_truncates_content_to_requested_character_limit(self) -> None:
        payload = b"<html><body>" + "音".encode() * 100 + b"</body></html>"
        response = FakeResponse(payload)
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe(
                "https://example.com/long",
                max_chars=20,
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["content"]), 20)

    def test_truncates_responses_that_exceed_byte_limit(self) -> None:
        response = FakeResponse(b"a" * (MAX_RESPONSE_BYTES + 1), "text/plain")
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe(
                "https://example.com/large",
                max_chars=MAX_CONTENT_CHARS,
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["content"]), MAX_CONTENT_CHARS)

    def test_empty_body_is_successful_and_does_not_fabricate_content(self) -> None:
        payload = (
            b"<html><head><title>empty</title></head><body></body></html>"
        )
        response = FakeResponse(payload)
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe("https://example.com/empty")

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["title"], "empty")
        self.assertEqual(result["content"], "")
        self.assertFalse(result["truncated"])

    def test_returns_readable_plain_text_and_json(self) -> None:
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(
                    b"first line\nsecond line",
                    "text/plain; charset=utf-8",
                ),
            ),
        ):
            plain_result, plain_error = fetch_web_safe(
                "https://example.com/readme.txt"
            )

        self.assertEqual(plain_error, "")
        assert plain_result is not None
        self.assertEqual(plain_result["content"], "first line\nsecond line")

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(
                    '{"name":"TuneAgent","items":[1,2]}'.encode(),
                    "application/json; charset=utf-8",
                ),
            ),
        ):
            json_result, json_error = fetch_web_safe(
                "https://example.com/data.json"
            )

        self.assertEqual(json_error, "")
        assert json_result is not None
        self.assertIn('"name": "TuneAgent"', json_result["content"])
        self.assertIn('"items": [', json_result["content"])

    def test_http_and_parse_errors_are_explicit(self) -> None:
        http_error = HTTPError(
            "https://example.com/missing",
            404,
            "Not Found",
            Message(),
            io.BytesIO(),
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=http_error,
            ),
        ):
            result, error = fetch_web_safe("https://example.com/missing")

        self.assertIsNone(result)
        self.assertIn("404", error)

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(b'{"broken":', "application/json"),
            ),
        ):
            result, error = fetch_web_safe("https://example.com/bad-json")

        self.assertIsNone(result)
        self.assertIn("JSON 解析失败", error)

    def test_rejects_unsupported_content_type(self) -> None:
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(b"%PDF", "application/pdf"),
            ),
        ):
            result, error = fetch_web_safe("https://example.com/file.pdf")

        self.assertIsNone(result)
        self.assertIn("不支持的网页类型", error)

    def test_rejects_non_http_protocol_and_private_url(self) -> None:
        result, error = fetch_web_safe("file:///etc/passwd")
        self.assertIsNone(result)
        self.assertIn("http/https", error)

        result, error = fetch_web_safe("http://127.0.0.1/")
        self.assertIsNone(result)
        self.assertIn("私网", error)

        result, error = fetch_web_safe("http://localhost/")
        self.assertIsNone(result)
        self.assertIn("本机", error)

    def test_rejects_public_hostname_resolving_to_private_address(self) -> None:
        with patch(
            "tuneagent.platforms.web_fetch.socket.getaddrinfo",
            return_value=_getaddrinfo("10.0.0.8"),
        ):
            result, error = fetch_web_safe("https://public-looking.example/")

        self.assertIsNone(result)
        self.assertIn("私网", error)

    def test_redirect_target_is_revalidated(self) -> None:
        handler = _SafeRedirectHandler()
        request = Request("https://example.com/start")
        with self.assertRaisesRegex(ValueError, "私网"):
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "http://169.254.169.254/latest/meta-data/",
            )
        with self.assertRaisesRegex(ValueError, "http/https"):
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "file:///etc/passwd",
            )

        limited_handler = _SafeRedirectHandler()
        limited_handler.redirect_count = MAX_REDIRECTS
        with self.assertRaisesRegex(ValueError, "重定向次数"):
            limited_handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "/next",
            )

    def test_executor_adds_web_fetch_tool_and_returns_json_content(self) -> None:
        fetched = {
            "ok": True,
            "url": "https://example.com/article",
            "final_url": "https://example.com/article",
            "title": "示例",
            "content": "正文",
            "truncated": False,
            "content_type": "text/html",
        }
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            return_value=(fetched, ""),
        ):
            result = MusicToolExecutor(
                PROJECT_ROOT,
                adapter_mode="mock",
            ).execute(
                "web_fetch",
                {"url": "https://example.com/article"},
            )

        self.assertTrue(result.ok)
        self.assertEqual(result.content, fetched)
        self.assertIn(
            "web_fetch",
            [tool["function"]["name"] for tool in TOOL_DEFINITIONS],
        )


if __name__ == "__main__":
    unittest.main()
