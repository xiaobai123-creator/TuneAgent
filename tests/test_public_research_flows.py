from __future__ import annotations

import contextlib
import json
import os
import re
import struct
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from unittest.mock import patch
from urllib.parse import urlsplit

from tuneagent.agent import research as research_module
from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.research import AgentLimits, WebResearchState
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.platforms import web_fetch
from tuneagent.platforms.firecrawl_fetch import (
    FirecrawlConfig,
    firecrawl_runtime_context,
)
from tuneagent.platforms.web_search import SearchResults

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _synthetic_line_chart_png() -> bytes:
    """Build a small, valid synthetic chart image without external deps."""

    width, height = 320, 180
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            color = (255, 255, 255)
            if 24 <= x <= 28 or 145 <= y <= 149:
                color = (35, 35, 35)
            orange_y = 55 + int(abs((x - 170) / 12))
            blue_y = 90 + int(abs((x - 170) / 16))
            if 30 <= x <= 305 and abs(y - orange_y) <= 1:
                color = (237, 125, 49)
            if 30 <= x <= 305 and abs(y - blue_y) <= 1:
                color = (68, 114, 196)
            rows.extend(color)
    raw = bytes(rows)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


SYNTHETIC_CHART_PNG = _synthetic_line_chart_png()


class LocalFixtureSite:
    """Bound localhost HTTP server used as a deterministic public-web fixture."""

    def __init__(
        self,
        routes: Mapping[
            str,
            tuple[int, Mapping[str, str], bytes],
        ],
    ) -> None:
        self.routes = dict(routes)
        self.requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> LocalFixtureSite:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requests.append(
                    {
                        "path": self.path,
                        "headers": {
                            key.casefold(): value
                            for key, value in self.headers.items()
                        },
                    }
                )
                route = site.routes.get(self.path)
                if route is None:
                    route = site.routes.get(urlsplit(self.path).path)
                if route is None:
                    body = b"not found"
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                status, headers, body = route
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                if "Content-Length" not in headers:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            Handler,
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="tuneagent-local-web-fixture",
            daemon=True,
        )
        self._thread.start()
        return self

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def count(self, path: str) -> int:
        return sum(
            1
            for request in self.requests
            if request["path"] == path
        )

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)


@contextlib.contextmanager
def _local_validation_allowed():
    """Allow only the localhost fixture while preserving production checks."""

    original = web_fetch._validate_remote_url

    def validate(url: str):
        parsed = urlsplit(str(url or "").strip())
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.username is None
            and parsed.password is None
        ):
            return parsed
        return original(url)

    with (
        patch.dict(
            os.environ,
            {
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            },
            clear=False,
        ),
        patch(
            "tuneagent.platforms.web_fetch._validate_remote_url",
            side_effect=validate,
        ),
    ):
        yield


def _tool_call(
    call_id: str,
    name: str,
    arguments: dict[str, Any],
) -> ToolCall:
    return ToolCall(
        id=call_id,
        name=name,
        arguments_json=json.dumps(arguments, ensure_ascii=False),
    )


def _completion(
    *calls: ToolCall,
    content: str = "",
) -> LLMCompletion:
    return LLMCompletion(
        content=content,
        tool_calls=tuple(calls),
        model_name="deepseek-flash",
    )


def _tool_payloads(messages: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            payload = json.loads(str(message.get("content") or ""))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads


class FixtureAgentLLM:
    def __init__(
        self,
        handler: Callable[[int, list[dict[str, Any]], list[dict[str, Any]]], LLMCompletion],
        *,
        vision_answer: str = "",
    ) -> None:
        self.handler = handler
        self.vision_answer = vision_answer
        self.calls = 0
        self.vision_calls = 0
        self.vision_questions: list[str] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek-flash")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del on_switch
        self.calls += 1
        return self.handler(self.calls, messages, tools)

    def complete_vision(self, image_reference: str, question: str):
        del image_reference
        self.vision_calls += 1
        self.vision_questions.append(question)
        return SimpleNamespace(
            content=json.dumps(
                {
                    "answer": self.vision_answer,
                    "confidence": 0.88,
                },
                ensure_ascii=False,
            ),
            model_name="forced-deepseek-flash",
        )


def _run_engine(
    llm: FixtureAgentLLM,
    user_text: str,
    *,
    limits: AgentLimits | None = None,
):
    tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
    engine = AgentEngine(
        llm,
        tools,
        limits=limits
        or AgentLimits(
            max_web_fetches=4,
            fetch_domain_interval_seconds=0,
        ),
    )
    with _local_validation_allowed():
        return engine.run_turn(user_text)


class PublicResearchFlowTests(unittest.TestCase):
    def test_dynamic_table_ignores_empty_shell_and_reads_rendered_rows(
        self,
    ) -> None:
        shell = (
            "<html><head><title>Dynamic records</title>"
            "<script src='/app.js'></script>"
            "<script src='/vendor.js'></script>"
            "<script src='/runtime.js'></script>"
            "</head><body><div id='root'></div>"
            "<script>SECRET_SCRIPT_TEXT</script></body></html>"
        ).encode("utf-8")
        rendered = (
            "<html><head><title>Dynamic records</title></head><body>"
            "<article><h1>公开记录</h1><table>"
            "<tr><td>2026-04-01</td><td>Alpha</td></tr>"
            "<tr><td>2026-04-02</td><td>Beta</td></tr>"
            "<tr><td>2026-04-03</td><td>Gamma</td></tr>"
            "</table><script>SECRET_RENDERED_SCRIPT</script>"
            "<p>以上三条记录来自本地合成的动态公开表格，用于验证空壳页面"
            "不能作为有效证据，而渲染后的可见正文能够稳定进入证据链。</p>"
            "</article></body></html>"
        )
        with LocalFixtureSite(
            {
                "/table": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    shell,
                )
            }
        ) as site:
            table_url = site.url("/table")
            with (
                _local_validation_allowed(),
                patch(
                    "tuneagent.platforms.web_fetch._browser_fallback_enabled",
                    return_value=False,
                ),
            ):
                static_result, static_error = web_fetch.fetch_web_safe(
                    table_url
                )
            self.assertEqual(static_error, "")
            assert static_result is not None
            self.assertEqual(static_result["content"], "")
            self.assertTrue(web_fetch.is_spa_shell(shell.decode()))
            state = WebResearchState(
                goal="读取动态表格",
                limits=AgentLimits(fetch_domain_interval_seconds=0),
            )
            valid, new_evidence, outcome = state.observe_fetch_result(
                static_result["content"],
                ok=True,
            )
            self.assertFalse(valid)
            self.assertFalse(new_evidence)
            self.assertEqual(outcome, "empty")
            self.assertEqual(state.valid_content_count, 0)

            def handler(call_number, messages, tools):
                del tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-table",
                            "web_fetch",
                            {"url": table_url},
                        )
                    )
                tool_payloads = _tool_payloads(messages)
                visible_content = str(tool_payloads[-1].get("content") or "")
                self.assertIn("2026-04-01", visible_content)
                self.assertIn("2026-04-03", visible_content)
                self.assertNotIn("SECRET_RENDERED_SCRIPT", visible_content)
                return _completion(
                    content=(
                        "动态表格可见记录为 3 条：2026-04-01 Alpha、"
                        "2026-04-02 Beta、2026-04-03 Gamma。"
                        f"来源：{table_url}"
                    )
                )

            llm = FixtureAgentLLM(handler)
            with (
                _local_validation_allowed(),
                patch(
                    "tuneagent.platforms.web_fetch._render_with_playwright",
                    return_value=rendered,
                ),
            ):
                result = AgentEngine(
                    llm,
                    MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
                    limits=AgentLimits(
                        max_web_fetches=4,
                        fetch_domain_interval_seconds=0,
                    ),
                ).run_turn(f"请读取公开动态记录：{table_url}")

        fetch_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        )
        self.assertEqual(fetch_step["renderer"], "playwright")
        self.assertEqual(fetch_step["valid_content"], True)
        self.assertEqual(result.research_trace[-1]["valid_content_count"], 1)
        self.assertEqual(
            fetch_step["evidence_summary"]["content_status"],
            "success",
        )
        self.assertGreater(
            fetch_step["evidence_summary"]["content_chars"],
            0,
        )
        self.assertIn("3 条", result.final_text)
        self.assertNotIn("SECRET_SCRIPT_TEXT", json.dumps(result.research_trace))
        self.assertNotIn("SECRET_RENDERED_SCRIPT", result.final_text)

    def test_pagination_follows_real_links_and_counts_target_month(self) -> None:
        def page(
            rows: list[str],
            *,
            links: list[str] | None = None,
        ) -> bytes:
            paragraphs = "".join(
                f"<li>{index}. {record}</li>"
                for index, record in enumerate(rows, start=1)
            )
            nav = "".join(links or [])
            return (
                "<html><body><article>"
                "<p>这是虚构机构公开公告栏目，下列文字均为本地测试数据，"
                "仅用于验证真实分页链接和目标月份计数，不包含真实信息。</p>"
                f"<ul>{paragraphs}</ul><nav>{nav}</nav>"
                "</article></body></html>"
            ).encode("utf-8")

        with LocalFixtureSite(
            {
                "/notices": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    page(
                        [
                            "2026-04-11 春季公开课",
                            "2026-04-02 校园开放日",
                        ],
                        links=[
                            '<a href="/notices?page=2">下一页</a>',
                            '<a href="/notices?page=3">第 3 页</a>',
                        ],
                    ),
                ),
                "/notices?page=2": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    page(
                        [
                            "2026-03-20 三月公告甲",
                            "2026-03-18 三月公告乙",
                            "2026-02-27 二月公告",
                        ],
                        links=[
                            '<a href="/notices?page=3">下一页</a>',
                        ],
                    ),
                ),
                "/notices?page=3": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    page(
                        [
                            "2026-03-05 三月公告丙",
                            "2026-03-01 三月公告丁",
                            "2026-01-15 一月公告",
                        ]
                    ),
                ),
            }
        ) as site:
            base_url = site.url("/notices")
            page_two_expected = f"{base_url}?page=2"
            page_three_expected = f"{base_url}?page=3"

            def handler(call_number, messages, tools):
                del tools
                payloads = _tool_payloads(messages)
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-page-1",
                            "web_fetch",
                            {"url": base_url},
                        )
                    )
                if call_number == 2:
                    page_one = next(
                        payload
                        for payload in payloads
                        if payload.get("url") == base_url
                    )
                    page_two = next(
                        link["url"]
                        for link in page_one["metadata"]["page_links"]
                        if link["url"].endswith("page=2")
                    )
                    return _completion(
                        _tool_call(
                            "fetch-page-2",
                            "web_fetch",
                            {"url": page_two},
                        )
                    )
                if call_number == 3:
                    page_two = next(
                        payload
                        for payload in payloads
                        if payload.get("url") == page_two_expected
                    )
                    page_three = next(
                        link["url"]
                        for link in page_two["metadata"]["page_links"]
                        if link["url"].endswith("page=3")
                    )
                    return _completion(
                        _tool_call(
                            "fetch-page-3",
                            "web_fetch",
                            {"url": page_three},
                        )
                    )
                records: list[str] = []
                for payload in payloads:
                    if payload.get("ok") is True:
                        records.extend(
                            re.findall(
                                r"2026-03-\d{2}",
                                str(payload.get("content") or ""),
                            )
                        )
                count = len(records)
                return _completion(
                    content=(
                        f"2026-03 目标月份共有 {count} 条记录。"
                        f"来源：{page_two_expected}，{page_three_expected}"
                    )
                )

            result = _run_engine(
                FixtureAgentLLM(handler),
                f"请按真实分页统计 2026-03 公告数量：{base_url}",
            )

        self.assertEqual(site.count("/notices"), 1)
        self.assertEqual(site.count("/notices?page=2"), 1)
        self.assertEqual(site.count("/notices?page=3"), 1)
        fetch_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        self.assertEqual(len(fetch_steps), 3)
        self.assertIn(
            page_two_expected,
            {
                link["url"]
                for link in fetch_steps[0]["navigation_links"]
            },
        )
        self.assertIn(
            page_three_expected,
            {
                link["url"]
                for link in fetch_steps[1]["navigation_links"]
            },
        )
        self.assertIn("共有 4 条", result.final_text)

    def test_ranking_post_finds_chart_and_never_fetches_avatar(self) -> None:
        post_html = (
            "<html><head><title>互动榜讨论</title></head><body><article>"
            "<p>这是一条公开互动榜单帖的说明文字，作者在正文中只说明完整名单"
            "已放在配图里，并补充了活动时间、统计口径与参与范围等背景信息，"
            "正文没有逐条写出名单，阅读时需要查看本帖的真实配图。</p>"
            '<img src="/avatar.png" alt="用户头像">'
            '<img src="/ranking.png" alt="互动榜配图">'
            "</article></body></html>"
        ).encode("utf-8")
        with LocalFixtureSite(
            {
                "/post": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    post_html,
                ),
                "/avatar.png": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                ),
                "/ranking.png": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                ),
            }
        ) as site:
            post_url = site.url("/post")
            avatar_url = site.url("/avatar.png")
            ranking_url = site.url("/ranking.png")

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-post",
                            "web_fetch",
                            {"url": post_url},
                        )
                    )
                if call_number == 2:
                    return _completion(
                        _tool_call(
                            "inspect-avatar",
                            "inspect_image",
                            {"url": avatar_url},
                        )
                    )
                if call_number == 3:
                    return _completion(
                        _tool_call(
                            "inspect-ranking",
                            "inspect_image",
                            {"url": ranking_url},
                        )
                    )
                return _completion(
                    content=(
                        "榜单配图显示第一名：VISION-7391。"
                        f"来源：{post_url}，{ranking_url}"
                    )
                )

            llm = FixtureAgentLLM(
                handler,
                vision_answer="榜单第一名：VISION-7391",
            )
            with patch(
                "tuneagent.agent.research._SOCIAL_POST_HOSTS",
                set(research_module._SOCIAL_POST_HOSTS) | {"127.0.0.1"},
            ):
                result = _run_engine(
                    llm,
                    f"查看这条微博互动榜前五名：{post_url}",
                )

        self.assertEqual(site.count("/avatar.png"), 0)
        self.assertEqual(site.count("/ranking.png"), 1)
        self.assertEqual(llm.vision_calls, 1)
        image_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        ]
        self.assertEqual(image_steps[0].get("blocked"), "decorative_image")
        self.assertEqual(image_steps[1]["outcome"], "success")
        self.assertIn("VISION-7391", result.final_text)

    def test_ranking_post_opaque_avatar_in_context_never_uses_budget(
        self,
    ) -> None:
        post_html = (
            "<html><head><title>互动榜讨论</title></head><body>"
            '<div class="profile-header">'
            '<span class="woo-avatar-wrap">'
            '<img src="/u/0084IxUXopaque.jpg">'
            "</span></div>"
            "<article><p>这是一条公开互动榜单帖的说明文字，正文只说明完整名单"
            "已经放在配图里，并补充统计口径与活动范围，没有逐条写出名单。</p>"
            '<img class="ranking-content" src="/images/0084chart.jpg" '
            'alt="本期榜单">'
            "</article></body></html>"
        ).encode("utf-8")
        with LocalFixtureSite(
            {
                "/post": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    post_html,
                ),
                "/u/0084IxUXopaque.jpg": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                ),
                "/images/0084chart.jpg": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                ),
            }
        ) as site:
            post_url = site.url("/post")
            avatar_url = site.url("/u/0084IxUXopaque.jpg")
            chart_url = site.url("/images/0084chart.jpg")

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-post",
                            "web_fetch",
                            {"url": post_url},
                        )
                    )
                if call_number == 2:
                    return _completion(
                        _tool_call(
                            "inspect-avatar",
                            "inspect_image",
                            {"url": avatar_url},
                        )
                    )
                if call_number == 3:
                    return _completion(
                        _tool_call(
                            "inspect-chart",
                            "inspect_image",
                            {"url": chart_url},
                        )
                    )
                return _completion(
                    content=(
                        "榜单配图显示第一名：VISION-7391。"
                        f"来源：{post_url}，{chart_url}"
                    )
                )

            llm = FixtureAgentLLM(
                handler,
                vision_answer="榜单第一名：VISION-7391",
            )
            with patch(
                "tuneagent.agent.research._SOCIAL_POST_HOSTS",
                set(research_module._SOCIAL_POST_HOSTS) | {"127.0.0.1"},
            ):
                result = _run_engine(
                    llm,
                    f"查看这条微博互动榜前五名：{post_url}",
                )

        self.assertEqual(site.count("/u/0084IxUXopaque.jpg"), 0)
        self.assertEqual(site.count("/images/0084chart.jpg"), 1)
        self.assertEqual(llm.vision_calls, 1)
        image_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        ]
        self.assertEqual(image_steps[0].get("blocked"), "decorative_image")
        self.assertEqual(image_steps[1]["outcome"], "success")
        self.assertIn("VISION-7391", result.final_text)

    def test_mixed_target_and_unrelated_authority_sources_use_budget_safely(
        self,
    ) -> None:
        target_path = "/targetarchive"
        target_html = (
            "<html><head><title>TargetArchive report</title></head><body>"
            "<article><p>@TargetArchive 2026 年公开报告正文，记录虚构项目"
            " Alpha-31 的阶段结论，并附带公开索引与修订说明，内容仅用于机制"
            " 回归，不包含真实机构或个人数据。</p></article></body></html>"
        ).encode("utf-8")
        with LocalFixtureSite(
            {
                target_path: (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    target_html,
                ),
                "/old": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    b"<html><body>UNRELATED_OLD_NOTICE</body></html>",
                ),
                "/files/2026-plan.pdf": (
                    200,
                    {"Content-Type": "application/pdf"},
                    b"%PDF-1.7 UNRELATED",
                ),
            }
        ) as site:
            target_url = site.url(target_path)
            unrelated_official = site.url("/old")
            unrelated_pdf = site.url("/files/2026-plan.pdf")

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "search-1",
                            "web_search",
                            {"query": "TargetArchive official report"},
                        )
                    )
                if call_number == 2:
                    return _completion(
                        _tool_call(
                            "fetch-target",
                            "web_fetch",
                            {"url": target_url},
                        ),
                        _tool_call(
                            "fetch-unrelated",
                            "web_fetch",
                            {"url": unrelated_official},
                        ),
                        _tool_call(
                            "fetch-pdf",
                            "web_fetch",
                            {"url": unrelated_pdf},
                        ),
                    )
                return _completion(
                    content=(
                        "TargetArchive 的公开报告记录 Alpha-31。"
                        f"来源：{target_url}"
                    )
                )

            search_items = [
                {
                    "title": "@TargetArchive 2026 official report",
                    "url": target_url,
                    "snippet": "TargetArchive report",
                    "authority_tier": "official",
                    "source": "fixture",
                    "sources": ["fixture"],
                },
                {
                    "title": "Unrelated department historical notice",
                    "url": unrelated_official,
                    "snippet": "Unrelated archive",
                    "authority_tier": "trusted",
                    "source": "fixture",
                    "sources": ["fixture"],
                },
                {
                    "title": "2026 plan for another office",
                    "url": unrelated_pdf,
                    "snippet": "Unrelated PDF",
                    "source": "fixture",
                    "sources": ["fixture"],
                },
            ]
            search_results = SearchResults(
                search_items,
                {
                    "fixture": {
                        "label": "Fixture",
                        "status": "success",
                        "count": len(search_items),
                        "error": "",
                        "error_type": "",
                    }
                },
            )
            with patch(
                "tuneagent.agent.tool_executor.search_web_safe",
                return_value=(search_results, ""),
            ):
                result = _run_engine(
                    FixtureAgentLLM(handler),
                    "查找 @TargetArchive 最新的官方报告",
                )

        self.assertEqual(site.count(target_path), 1)
        self.assertEqual(site.count("/old"), 0)
        self.assertEqual(site.count("/files/2026-plan.pdf"), 0)
        blocked = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch" and step.get("blocked")
        ]
        self.assertEqual(len(blocked), 2)
        self.assertTrue(all(step["queue_blocked"] for step in blocked))
        self.assertEqual(result.research_trace[-1]["fetch_calls"], 1)
        self.assertEqual(result.research_trace[-1]["search_calls"], 1)
        self.assertIn("Alpha-31", result.final_text)

    def test_public_mirror_conflict_keeps_both_sources_distinct(self) -> None:
        original_body = (
            "AlphaRecord 官方页面记录当前公开版本为 Alpha-17。"
            "本段为虚构公开正文，仅用于验证一手来源与镜像来源的证据边界，"
            "页面没有登录、付费或隐藏访问要求，内容可公开读取。"
            "为了满足公开正文长度校验，本段继续补充背景说明：该虚构项目"
            "按季度公开更新，所有字段均直接可见且不依赖客户端脚本。"
        ).encode("utf-8")
        mirror_body = (
            "AlphaRecord 公开镜像页面将同一版本写为 Alpha-19，"
            "并说明镜像可能存在同步延迟。本页为虚构镜像正文，"
            "并非机构一手页面，不能冒充官方原文。"
            "为了满足公开正文长度校验，本段继续补充镜像说明：镜像站"
            "只做公开缓存，不提供账号登录，也不保证与一手页面同步。"
        ).encode("utf-8")
        with LocalFixtureSite(
            {
                "/original": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    f"<html><body><article>{original_body.decode()}</article></body></html>".encode(),
                ),
                "/mirror": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    f"<html><body><article>{mirror_body.decode()}</article></body></html>".encode(),
                ),
            }
        ) as site:
            original_url = site.url("/original")
            mirror_url = site.url("/mirror")
            search_items = [
                {
                    "title": "@AlphaRecord official statement",
                    "url": original_url,
                    "snippet": "Official AlphaRecord page",
                    "authority_tier": "official",
                    "source": "fixture",
                    "sources": ["fixture"],
                },
                {
                    "title": "@AlphaRecord public mirror",
                    "url": mirror_url,
                    "snippet": "Public mirror copy",
                    "source": "fixture",
                    "sources": ["fixture"],
                },
            ]
            state = WebResearchState(goal="核对 @AlphaRecord 的公开版本")
            state.observe_search_results(
                search_items,
                query="AlphaRecord public version",
            )
            self.assertEqual(
                state.key_source_urls,
                {original_url: "official"},
            )
            self.assertNotIn(mirror_url, state.key_source_urls)
            search_results = SearchResults(
                search_items,
                {
                    "fixture": {
                        "label": "Fixture",
                        "status": "success",
                        "count": 2,
                        "error": "",
                        "error_type": "",
                    }
                },
            )

            def handler(call_number, messages, tools):
                del tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "search-1",
                            "web_search",
                            {"query": "AlphaRecord public version"},
                        )
                    )
                if call_number == 2:
                    return _completion(
                        _tool_call(
                            "fetch-original",
                            "web_fetch",
                            {"url": original_url},
                        ),
                        _tool_call(
                            "fetch-mirror",
                            "web_fetch",
                            {"url": mirror_url},
                        ),
                    )
                payloads = _tool_payloads(messages)
                by_url = {
                    payload.get("url"): payload
                    for payload in payloads
                    if payload.get("ok") is True
                }
                self.assertIn("Alpha-17", by_url[original_url]["content"])
                self.assertIn("Alpha-19", by_url[mirror_url]["content"])
                return _completion(
                    content=(
                        "公开原文写 Alpha-17；公开镜像写 Alpha-19，"
                        "镜像不冒充官方正文。"
                        f"来源：{original_url}，{mirror_url}"
                    )
                )

            with patch(
                "tuneagent.agent.tool_executor.search_web_safe",
                return_value=(search_results, ""),
            ):
                result = _run_engine(
                    FixtureAgentLLM(handler),
                    "核对 @AlphaRecord 的最新公开版本",
                )

        fetch_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        self.assertEqual(len(fetch_steps), 2)
        self.assertTrue(all(step["valid_content"] for step in fetch_steps))
        self.assertIn("Alpha-17", result.final_text)
        self.assertIn("Alpha-19", result.final_text)
        self.assertIn("不冒充官方正文", result.final_text)

    def test_primary_403_uses_firecrawl_with_single_fetch_budget(self) -> None:
        final_url = ""
        with LocalFixtureSite(
            {
                "/limited": (
                    403,
                    {"Content-Type": "text/html; charset=utf-8"},
                    b"<html><body>Forbidden for direct client</body></html>",
                ),
                "/recovered": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    b"<html><body>Recovered rendered evidence</body></html>",
                ),
                "/chart.png": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                ),
            }
        ) as site:
            original_url = site.url("/limited")
            final_url = site.url("/recovered")
            chart_url = site.url("/chart.png")
            firecrawl_payload = {
                "success": True,
                "data": {
                    "markdown": (
                        "Recovered rendered evidence from a public fallback. "
                        "This fictional body is long enough to be valid evidence."
                    ),
                    "metadata": {
                        "title": "Recovered page",
                        "sourceURL": final_url,
                        "statusCode": 200,
                        "contentType": "text/markdown",
                    },
                    "images": [
                        {
                            "url": chart_url,
                            "title": "Recovered chart",
                        }
                    ],
                },
            }
            config = FirecrawlConfig(
                api_key="fc-integration-secret",
                fallback_enabled=True,
            )

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-limited",
                            "web_fetch",
                            {"url": original_url},
                        )
                    )
                return _completion(
                    content=(
                        "后备已读到公开正文 Recovered rendered evidence。"
                        f"来源：{final_url}"
                    )
                )

            llm = FixtureAgentLLM(handler)
            with (
                firecrawl_runtime_context(config),
                patch(
                    "tuneagent.platforms.firecrawl_fetch._post_json",
                    return_value=(
                        json.dumps(
                            firecrawl_payload,
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        "application/json",
                    ),
                ) as firecrawl_request,
            ):
                result = _run_engine(llm, f"读取公开页面：{original_url}")

        self.assertEqual(firecrawl_request.call_count, 1)
        self.assertEqual(site.count("/limited"), 1)
        self.assertEqual(site.count("/recovered"), 0)
        fetch_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        )
        self.assertEqual(fetch_step["renderer"], "firecrawl")
        self.assertEqual(fetch_step["final_url"], final_url)
        self.assertEqual(fetch_step["firecrawl_fallback"], "success")
        self.assertIn(chart_url, fetch_step["asset_urls"])
        self.assertEqual(result.research_trace[-1]["fetch_calls"], 1)
        self.assertEqual(llm.calls, 2)
        self.assertIn("Recovered rendered evidence", result.final_text)

    def test_firecrawl_failure_keeps_dual_diagnostic_without_extra_model_call(
        self,
    ) -> None:
        with LocalFixtureSite(
            {
                "/unavailable": (
                    403,
                    {"Content-Type": "text/html; charset=utf-8"},
                    b"<html><body>Forbidden</body></html>",
                )
            }
        ) as site:
            url = site.url("/unavailable")
            config = FirecrawlConfig(
                api_key="fc-FAILURE-SECRET",
                fallback_enabled=True,
            )

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-unavailable",
                            "web_fetch",
                            {"url": url},
                        )
                    )
                return _completion(
                    content=(
                        "主抓取返回 403，公开后备也失败；未获得正文。"
                        f"来源：{url}"
                    )
                )

            llm = FixtureAgentLLM(handler)
            with (
                firecrawl_runtime_context(config),
                patch(
                    "tuneagent.platforms.firecrawl_fetch._post_json",
                    side_effect=RuntimeError(
                        "Firecrawl HTTP 502 for fc-FAILURE-SECRET"
                    ),
                ),
            ):
                result = _run_engine(llm, f"读取公开页面：{url}")

        self.assertEqual(llm.calls, 2)
        self.assertEqual(result.research_trace[-1]["fetch_calls"], 1)
        fetch_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        )
        self.assertIn("403", fetch_step["failure_reason"])
        self.assertIn("Firecrawl 后备失败", fetch_step["failure_reason"])
        self.assertNotIn("fc-FAILURE-SECRET", fetch_step["failure_reason"])
        self.assertNotIn("fc-FAILURE-SECRET", result.final_text)

    def test_visual_epoch_comparison_requires_all_points_and_unreadable(self) -> None:
        point_answer = "\n".join(
            [
                "epoch 1：橙色高于蓝色",
                "epoch 2：蓝色高于橙色",
                "epoch 3：橙色高于蓝色",
                "epoch 4：蓝色高于橙色",
                "epoch 5：两条曲线重合",
                "epoch 6：橙色高于蓝色",
                "epoch 7：无法辨认",
                "epoch 8：蓝色高于橙色",
                "epoch 9：橙色高于蓝色",
                "epoch 10：蓝色高于橙色",
            ]
        )
        with LocalFixtureSite(
            {
                "/chart.png": (
                    200,
                    {"Content-Type": "image/png"},
                    SYNTHETIC_CHART_PNG,
                )
            }
        ) as site:
            chart_url = site.url("/chart.png")

            def make_handler():
                def handler(call_number, messages, tools):
                    del tools
                    if call_number == 1:
                        return _completion(
                            _tool_call(
                                "inspect-chart",
                                "inspect_image",
                                {"url": chart_url},
                            )
                        )
                    payloads = _tool_payloads(messages)
                    result = payloads[-1]
                    if result.get("ok") is True:
                        return _completion(
                            content=(
                                str(result["answer"])
                                + f"\n来源：{chart_url}"
                            )
                        )
                    return _completion(
                        content=(
                            "图例和坐标轴可见，但逐点关系无法确认。"
                            f"来源：{chart_url}"
                        )
                    )

                return handler

            complete_llm = FixtureAgentLLM(
                make_handler(),
                vision_answer=point_answer,
            )
            complete_result = _run_engine(
                complete_llm,
                (
                    "读取这张折线图，逐点说明前 10 个整数 epoch "
                    "的橙/蓝高低关系："
                    f"{chart_url}"
                ),
            )
            self.assertEqual(complete_llm.vision_calls, 1)
            self.assertEqual(
                complete_result.research_trace[-1]["visual_evidence_count"],
                1,
            )
            for point in range(1, 11):
                self.assertIn(f"epoch {point}", complete_result.final_text)
            self.assertIn("epoch 7：无法辨认", complete_result.final_text)
            self.assertIn(
                "前 10 个整数 epoch",
                complete_llm.vision_questions[0],
            )

            incomplete_llm = FixtureAgentLLM(
                make_handler(),
                vision_answer=(
                    "图例：橙色曲线和蓝色曲线；横轴是 epoch，"
                    "纵轴是 accuracy，坐标轴覆盖 1 到 10。"
                ),
            )
            incomplete_result = _run_engine(
                incomplete_llm,
                (
                    "读取这张折线图，逐点说明前 10 个整数 epoch "
                    "的橙/蓝高低关系："
                    f"{chart_url}"
                ),
            )

        self.assertEqual(incomplete_llm.vision_calls, 1)
        inspect_step = next(
            step
            for step in incomplete_result.research_trace
            if step.get("type") == "inspect_image"
        )
        self.assertEqual(inspect_step["outcome"], "error")
        self.assertIn("未逐点覆盖 epoch 1–10", inspect_step["error"])
        self.assertIn(
            "图片视觉读取诊断（不等同于“未找到”）",
            incomplete_result.final_text,
        )
        self.assertIn("不能只返回图例或坐标轴", incomplete_result.final_text)

    def test_redirect_to_login_is_access_boundary_without_cookie_bypass(
        self,
    ) -> None:
        login_html = (
            "<html><head><title>登录</title></head><body>"
            "<p>请登录后查看该页面。</p>"
            "<form action='/login' method='post'>"
            "<input name='email' type='email'>"
            "<input name='password' type='password'>"
            "<button>登录</button></form></body></html>"
        ).encode("utf-8")
        with LocalFixtureSite(
            {
                "/private": (
                    302,
                    {"Location": "/login"},
                    b"",
                ),
                "/login": (
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    login_html,
                ),
            }
        ) as site:
            private_url = site.url("/private")

            def handler(call_number, messages, tools):
                del messages, tools
                if call_number == 1:
                    return _completion(
                        _tool_call(
                            "fetch-private",
                            "web_fetch",
                            {"url": private_url},
                        )
                    )
                return _completion(
                    content=(
                        "该页面需要登录或访问权限；未使用 Cookie，"
                        f"也未尝试规避访问控制。来源：{private_url}"
                    )
                )

            config = FirecrawlConfig(
                api_key="fc-not-used",
                fallback_enabled=True,
            )
            with (
                firecrawl_runtime_context(config),
                patch(
                    "tuneagent.platforms.web_fetch.fetch_firecrawl_public"
                ) as firecrawl_mock,
            ):
                result = _run_engine(
                    FixtureAgentLLM(handler),
                    f"读取公开页面：{private_url}",
                )

        self.assertEqual(site.count("/private"), 1)
        self.assertEqual(site.count("/login"), 1)
        self.assertFalse(firecrawl_mock.called)
        self.assertTrue(
            all(
                "cookie" not in request["headers"]
                for request in site.requests
            )
        )
        fetch_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        )
        self.assertEqual(fetch_step["failure_kind"], "access_boundary")
        self.assertIn("需要登录或访问权限", fetch_step["failure_reason"])
        self.assertIn("未使用 Cookie", result.final_text)


if __name__ == "__main__":
    unittest.main()
