from __future__ import annotations

import io
import os
import socket
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import Mock

from tuneagent.agent.tool_executor import MusicToolExecutor, TOOL_DEFINITIONS
from tuneagent.platforms.web_fetch import (
    MAX_CONTENT_CHARS,
    MAX_REDIRECTS,
    MAX_RESPONSE_BYTES,
    _SafeRedirectHandler,
    _head_media,
    _render_with_playwright,
    _validate_remote_url,
    _verify_media_assets,
    fetch_web_safe,
    harness_trusted_proxy_context,
    is_spa_shell,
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


class FakePlaywrightPage:
    def __init__(
        self,
        html: str,
        route_urls: list[str] | None = None,
    ) -> None:
        self.html = html
        self.route_urls = list(route_urls or ())
        self.routes: list[FakePlaywrightRoute] = []
        self.route_handler = None
        self.goto_url = ""

    def route(self, pattern: str, handler) -> None:
        del pattern
        self.route_handler = handler

    def goto(self, url: str, **kwargs) -> None:
        del kwargs
        self.goto_url = url
        for route_url in self.route_urls:
            route = FakePlaywrightRoute(route_url)
            self.routes.append(route)
            if self.route_handler is not None:
                self.route_handler(route)

    def content(self) -> str:
        return self.html


class FakePlaywrightRoute:
    def __init__(self, url: str) -> None:
        self.request = SimpleNamespace(url=url)
        self.aborted = False
        self.continued = False

    def abort(self) -> None:
        self.aborted = True

    def continue_(self) -> None:
        self.continued = True


class FakePlaywrightContext:
    def __init__(
        self,
        html: str,
        route_urls: list[str] | None = None,
    ) -> None:
        self.page = FakePlaywrightPage(html, route_urls)
        self.closed = False

    def new_page(self) -> FakePlaywrightPage:
        return self.page

    def close(self) -> None:
        self.closed = True


class FakePlaywrightBrowser:
    def __init__(
        self,
        html: str,
        route_urls: list[str] | None = None,
    ) -> None:
        self.context = FakePlaywrightContext(html, route_urls)
        self.closed = False

    def new_context(self) -> FakePlaywrightContext:
        return self.context

    def close(self) -> None:
        self.closed = True


class FakeChromium:
    def __init__(self, browser: FakePlaywrightBrowser) -> None:
        self.browser = browser
        self.launch_kwargs = {}

    def launch(self, **kwargs) -> FakePlaywrightBrowser:
        self.launch_kwargs = kwargs
        return self.browser


class FakePlaywright:
    def __init__(
        self,
        html: str,
        route_urls: list[str] | None = None,
    ) -> None:
        self.browser = FakePlaywrightBrowser(html, route_urls)
        self.chromium = FakeChromium(self.browser)


class FakePlaywrightFactory:
    def __init__(
        self,
        html: str,
        route_urls: list[str] | None = None,
    ) -> None:
        self.playwright = FakePlaywright(html, route_urls)

    def __enter__(self) -> FakePlaywright:
        return self.playwright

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

    def test_extracts_open_graph_json_ld_and_lazy_media(self) -> None:
        payload = b"""
        <html>
          <head>
            <title>Media page</title>
            <meta property="og:title" content="OG title">
            <meta property="og:description" content="OG description">
            <meta property="og:image" content="/media/hero.jpg">
            <meta name="twitter:image" content="https://cdn.example/twitter.png">
            <meta property="og:video" content="/media/demo.mp4">
            <link rel="canonical" href="/canonical">
            <script type="application/ld+json">
              {"@type":"ImageObject","contentUrl":"/json/image.webp",
               "name":"JSON image"}
            </script>
          </head>
          <body>
            <article>Visible article text for media extraction.</article>
            <img data-src="/lazy/photo.gif" alt="Lazy GIF">
            <video><source src="/videos/clip.webm"></video>
          </body>
        </html>
        """
        response = FakeResponse(payload)
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe("https://example.com/page")

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["metadata"]["og:title"], "OG title")
        self.assertEqual(
            result["metadata"]["canonical_url"],
            "https://example.com/canonical",
        )
        urls = [asset["url"] for asset in result["assets"]]
        self.assertIn("https://example.com/media/hero.jpg", urls)
        self.assertIn("https://cdn.example/twitter.png", urls)
        self.assertIn("https://example.com/media/demo.mp4", urls)
        self.assertIn("https://example.com/json/image.webp", urls)
        self.assertIn("https://example.com/lazy/photo.gif", urls)
        self.assertIn("https://example.com/videos/clip.webm", urls)
        self.assertEqual(result["verified_asset_urls"], [])
        self.assertTrue(all(not asset["verified"] for asset in result["assets"]))

    def test_media_assets_are_capped_and_deduplicated(self) -> None:
        images = "".join(
            f'<img src="/image-{index}.png">' for index in range(25)
        )
        response = FakeResponse(
            f"<html><body>{images}<img src='/image-0.png'></body></html>".encode()
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe("https://example.com/gallery")

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(len(result["assets"]), 20)
        self.assertEqual(
            len({asset["url"] for asset in result["assets"]}),
            20,
        )

    def test_auto_head_only_runs_for_media_intent_and_limits_three(self) -> None:
        images = "".join(
            f'<img src="/image-{index}.png">' for index in range(5)
        )
        payload = f"<html><body>{images}</body></html>".encode()

        def run(media_intent: bool):
            response = FakeResponse(payload)
            with (
                patch("tuneagent.platforms.web_fetch._validate_remote_url"),
                patch(
                    "tuneagent.platforms.web_fetch._open_url",
                    return_value=response,
                ),
                patch(
                    "tuneagent.platforms.web_fetch._head_media",
                    side_effect=lambda asset: {
                        **asset,
                        "verified": True,
                        "http_status": 200,
                    },
                ) as head_mock,
            ):
                result, error = fetch_web_safe(
                    "https://example.com/gallery",
                    media_intent=media_intent,
                )
            return result, error, head_mock

        normal_result, normal_error, normal_head = run(False)
        media_result, media_error, media_head = run(True)

        self.assertEqual(normal_error, "")
        self.assertEqual(media_error, "")
        self.assertEqual(normal_head.call_count, 0)
        self.assertEqual(media_head.call_count, 3)
        assert normal_result is not None and media_result is not None
        self.assertEqual(normal_result["verified_asset_urls"], [])
        self.assertEqual(len(media_result["verified_asset_urls"]), 3)

    def test_head_media_success_and_failure_paths(self) -> None:
        success_opener = Mock()
        success_opener.open.return_value = FakeResponse(
            b"",
            "image/gif",
            final_url="https://cdn.example/final.gif",
        )
        success_opener.open.return_value.headers["Content-Length"] = "123"
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=success_opener,
            ),
        ):
            verified = _head_media(
                {"url": "https://cdn.example/a.gif", "verified": False}
            )

        self.assertTrue(verified["verified"])
        self.assertEqual(verified["media_type"], "image/gif")
        self.assertEqual(verified["content_length"], 123)
        self.assertEqual(verified["url"], "https://cdn.example/final.gif")

        failure_opener = Mock()
        failure_opener.open.side_effect = HTTPError(
            "https://cdn.example/a.gif",
            403,
            "Forbidden",
            Message(),
            io.BytesIO(),
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=failure_opener,
            ),
        ):
            failed = _verify_media_assets(
                [{"url": "https://cdn.example/a.gif", "verified": False}]
            )[0]

        self.assertFalse(failed["verified"])
        self.assertIn("HTTPError", failed["verification_error"])

        timeout_opener = Mock()
        timeout_opener.open.side_effect = TimeoutError("timed out")
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=timeout_opener,
            ),
        ):
            timed_out = _verify_media_assets(
                [{"url": "https://cdn.example/slow.gif", "verified": False}]
            )[0]

        self.assertFalse(timed_out["verified"])
        self.assertIn("TimeoutError", timed_out["verification_error"])

    def test_head_media_rejects_private_address(self) -> None:
        with patch(
            "tuneagent.platforms.web_fetch.socket.getaddrinfo",
            return_value=_getaddrinfo("10.0.0.8"),
        ):
            with self.assertRaisesRegex(ValueError, "私网"):
                _head_media(
                    {"url": "https://public-looking.example/a.gif"}
                )

    def test_fetches_direct_media_without_body(self) -> None:
        response = FakeResponse(
            b"GIF89a",
            "image/gif; charset=binary",
            final_url="https://cdn.example/a.gif",
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = fetch_web_safe("https://cdn.example/a.gif")

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["content"], "")
        self.assertTrue(result["artifact"]["verified"])
        self.assertEqual(result["artifact"]["media_type"], "image/gif")
        self.assertEqual(
            result["verified_asset_urls"],
            ["https://cdn.example/a.gif"],
        )

    def test_spa_shell_detection(self) -> None:
        spa = """
        <html><head>
          <script src="/app.js"></script>
          <script src="/vendor.js"></script>
          <script>window.__DATA__ = {}</script>
        </head><body><div id="root"></div></body></html>
        """
        short_normal = """
        <html><body><article><h1>Hello</h1>
        <p>A complete short page.</p></article></body></html>
        """
        long_normal = """
        <html><body><div id="app"><article>
        <p>""" + ("Normal article text. " * 20) + """</p>
        </article></div><script src="/one.js"></script></body></html>
        """

        self.assertTrue(is_spa_shell(spa))
        self.assertFalse(is_spa_shell(short_normal))
        self.assertFalse(is_spa_shell(long_normal))

    def test_short_normal_page_does_not_trigger_browser(self) -> None:
        response = FakeResponse(
            b"<html><body><article>Short complete page.</article></body></html>"
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
            patch(
                "tuneagent.platforms.web_fetch._render_with_playwright"
            ) as render_mock,
        ):
            result, error = fetch_web_safe("https://example.com/short")

        self.assertEqual(error, "")
        self.assertEqual(render_mock.call_count, 0)
        assert result is not None
        self.assertEqual(result["renderer"], "static")

    def test_playwright_success_uses_injected_fake(self) -> None:
        static_html = (
            "<html><head>"
            "<script src='/a.js'></script>"
            "<script src='/b.js'></script>"
            "<script>window.app = {}</script>"
            "</head><body><div id='root'></div></body></html>"
        ).encode()
        rendered_html = """
        <html><head><title>Rendered</title>
        <meta property="og:image" content="/rendered.jpg"></head>
        <body><article>Rendered article body.</article></body></html>
        """
        response = FakeResponse(static_html)
        factory = FakePlaywrightFactory(rendered_html)
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
            patch(
                "tuneagent.platforms.web_fetch._browser_fallback_enabled",
                return_value=True,
            ),
        ):
            result, error = fetch_web_safe(
                "https://example.com/spa",
                playwright_factory=lambda: factory,
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["renderer"], "playwright")
        self.assertEqual(result["title"], "Rendered")
        self.assertIn("Rendered article body", result["content"])
        self.assertEqual(
            result["assets"][0]["url"],
            "https://example.com/rendered.jpg",
        )
        self.assertTrue(factory.playwright.browser.closed)
        self.assertTrue(factory.playwright.browser.context.closed)

    def test_playwright_failures_fall_back_to_static(self) -> None:
        static_html = (
            "<html><head>"
            "<script src='/a.js'></script>"
            "<script src='/b.js'></script>"
            "<script>window.app = {}</script>"
            "</head><body><div id='root'></div></body></html>"
        ).encode()

        def factory_error(error: Exception):
            def factory():
                raise error

            return factory

        for error in (ImportError("missing"), TimeoutError("timed out")):
            with self.subTest(error=type(error).__name__):
                response = FakeResponse(static_html)
                with (
                    patch(
                        "tuneagent.platforms.web_fetch._validate_remote_url"
                    ),
                    patch(
                        "tuneagent.platforms.web_fetch._open_url",
                        return_value=response,
                    ),
                    patch(
                        "tuneagent.platforms.web_fetch._browser_fallback_enabled",
                        return_value=True,
                    ),
                ):
                    result, fetch_error = fetch_web_safe(
                        "https://example.com/spa",
                        playwright_factory=factory_error(error),
                    )
                self.assertEqual(fetch_error, "")
                assert result is not None
                self.assertEqual(result["renderer"], "static")
                self.assertIn(
                    type(error).__name__,
                    result["metadata"]["renderer_error"],
                )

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

    def test_accepts_ipv6_global_unicast_without_proxy(self) -> None:
        for address in ("2001:4860:4860::8888", "2001::1"):
            with self.subTest(address=address):
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch(
                        "tuneagent.platforms.web_fetch.socket.getaddrinfo",
                        return_value=_getaddrinfo(address),
                    ),
                ):
                    parsed = _validate_remote_url(
                        "https://public-ipv6.example/article"
                    )

                self.assertEqual(parsed.hostname, "public-ipv6.example")

        for address in (
            "fd00::1",
            "fe80::1",
            "2001:db8::1",
            "2002:7f00:1::1",
        ):
            with self.subTest(address=address):
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch(
                        "tuneagent.platforms.web_fetch.socket.getaddrinfo",
                        return_value=_getaddrinfo(address),
                    ),
                    self.assertRaisesRegex(ValueError, "私网"),
                ):
                    _validate_remote_url(
                        "https://public-ipv6.example/article"
                    )

    def test_proxy_environment_does_not_skip_dns_precheck(
        self,
    ) -> None:
        proxy_env = {
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
        }
        with (
            patch.dict(os.environ, proxy_env, clear=True),
            patch(
                "tuneagent.platforms.web_fetch.socket.getaddrinfo",
                return_value=_getaddrinfo("127.0.0.1"),
            ) as getaddrinfo,
            self.assertRaisesRegex(ValueError, "私网"),
        ):
            _validate_remote_url(
                "https://www.youtube.com/@NGCTaiwan/videos"
            )

        getaddrinfo.assert_called_once()

    def test_harness_trusted_proxy_context_skips_domain_dns_but_keeps_hard_blocks(
        self,
    ) -> None:
        proxy_env = {
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
        }
        with (
            patch.dict(os.environ, proxy_env, clear=True),
            harness_trusted_proxy_context(enabled=True),
            patch(
                "tuneagent.platforms.web_fetch.socket.getaddrinfo",
                return_value=_getaddrinfo("127.0.0.1"),
            ) as getaddrinfo,
        ):
            parsed = _validate_remote_url(
                "https://www.youtube.com/@NGCTaiwan/videos"
            )

        self.assertEqual(parsed.hostname, "www.youtube.com")
        getaddrinfo.assert_not_called()

        with harness_trusted_proxy_context(enabled=True):
            for url in (
                "https://127.0.0.1/",
                "https://169.254.169.254/latest/meta-data/",
            ):
                with self.subTest(url=url):
                    with self.assertRaisesRegex(ValueError, "私网"):
                        _validate_remote_url(url)
            with self.assertRaisesRegex(ValueError, "云元数据"):
                _validate_remote_url(
                    "https://metadata.google.internal/latest/meta-data/"
                )

    def test_public_redirect_to_private_resolving_domain_is_blocked(
        self,
    ) -> None:
        def resolve(hostname: str, port: int, *, type: int):
            del port, type
            if hostname == "internal.example":
                return _getaddrinfo("127.0.0.1")
            return _getaddrinfo("93.184.216.34")

        handler = _SafeRedirectHandler()
        request = Request("https://public.example/start")
        with (
            patch(
                "tuneagent.platforms.web_fetch.socket.getaddrinfo",
                side_effect=resolve,
            ),
            self.assertRaisesRegex(ValueError, "私网"),
        ):
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "https://internal.example/private",
            )

    def test_playwright_subresources_use_unified_security_policy(
        self,
    ) -> None:
        factory = FakePlaywrightFactory(
            "<html><body>rendered</body></html>",
            route_urls=[
                "https://public.example/app.js",
                "http://127.0.0.1/private.js",
            ],
        )

        def resolve(hostname: str, port: int, *, type: int):
            del port, type
            if hostname == "public.example":
                return _getaddrinfo("93.184.216.34")
            return _getaddrinfo(hostname)

        with patch(
            "tuneagent.platforms.web_fetch.socket.getaddrinfo",
            side_effect=resolve,
        ):
            rendered = _render_with_playwright(
                "https://public.example/spa",
                playwright_factory=lambda: factory,
            )

        self.assertIn("rendered", rendered)
        routes = factory.playwright.browser.context.page.routes
        self.assertEqual(len(routes), 2)
        self.assertTrue(routes[0].continued)
        self.assertFalse(routes[0].aborted)
        self.assertTrue(routes[1].aborted)
        self.assertFalse(routes[1].continued)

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
