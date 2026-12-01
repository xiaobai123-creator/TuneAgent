from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")

from tuneagent.agent.events import AgentTurnResult
from tuneagent.ui.service import (
    DEFAULT_PLATFORM_LABEL,
    RESULT_HEADERS,
    available_platforms,
    run_search,
    run_web_query,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

WEB_TRACE = (
    {
        "type": "web_search",
        "step": 1,
        "query": "测试查询",
        "provider_status": {
            "tavily": {"status": "success", "count": 2},
            "deepseek": {"status": "success", "count": 1},
            "bing": {"status": "success", "count": 1},
        },
        "elapsed_ms": 2000,
    },
    {
        "type": "web_fetch",
        "step": 2,
        "title": "示例页面",
        "url": "https://example.com/article",
        "final_url": "https://example.com/article",
        "outcome": "success",
        "valid_content": True,
        "content_chars": 1200,
        "elapsed_ms": 3000,
        "content": "SECRET-BODY",
    },
    {
        "type": "stop",
        "step": 3,
        "message": "证据足够",
        "valid_content_count": 1,
        "elapsed_ms": 5000,
    },
)


class FakeAgentEngine:
    def __init__(self, response: AgentTurnResult | Exception) -> None:
        self.response = response
        self.requests: list[str] = []

    def run_turn(self, request_text: str) -> AgentTurnResult:
        self.requests.append(request_text)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class UIServiceTests(unittest.TestCase):
    def test_normal_search_returns_table_and_report(self) -> None:
        result = run_search("国风 按热度 前15")

        self.assertTrue(result.success)
        self.assertEqual(len(result.rows), 15)
        self.assertEqual(len(result.rows[0]), len(RESULT_HEADERS))
        self.assertEqual(result.rows[0][1], "落了白")
        self.assertEqual(result.rows[0][2], "蒋雪儿Snow.J")
        self.assertIn("原始 20 条 -> 去重后 20 条", result.report_markdown)
        self.assertIn("免费", result.report_markdown)
        self.assertIn("权限未检测", result.report_markdown)
        self.assertIn("原始榜单顺序", result.report_markdown)

    def test_like_sort_shows_fallback_reason(self) -> None:
        result = run_search("国风 按点赞 前15")

        self.assertTrue(result.success)
        self.assertIn("歌曲 ID 降序（回退）", result.report_markdown)
        self.assertIn("缺少点赞量", result.report_markdown)
        self.assertEqual(result.rows[0][1], "牡丹亭")

    def test_empty_input_returns_friendly_error(self) -> None:
        result = run_search("   ")

        self.assertFalse(result.success)
        self.assertEqual(result.rows, [])
        self.assertIn("请输入搜索请求", result.status_markdown)

    def test_unknown_keyword_and_platform_do_not_raise(self) -> None:
        no_result = run_search("不存在的关键词 按热度 前15")
        self.assertFalse(no_result.success)
        self.assertEqual(no_result.rows, [])
        self.assertIn("没有找到结果", no_result.status_markdown)

        bad_platform = run_search("国风 按热度 前15", "未知平台")
        self.assertFalse(bad_platform.success)
        self.assertIn("暂不支持平台", bad_platform.status_markdown)

    def test_platform_registry_exposes_mock_platform(self) -> None:
        self.assertEqual(available_platforms(), (DEFAULT_PLATFORM_LABEL,))

    def test_web_query_returns_answer_summary_and_trace(self) -> None:
        engine = FakeAgentEngine(
            AgentTurnResult(
                final_text="最终回答",
                events=(),
                research_trace=tuple(WEB_TRACE),
            )
        )

        result = run_web_query("测试问题", engine=engine)  # type: ignore[arg-type]

        self.assertEqual(engine.requests, ["测试问题"])
        self.assertEqual(result.final_answer, "最终回答")
        self.assertIn("阅读 1 篇正文", result.summary)
        self.assertIn("5 秒", result.summary)
        self.assertNotIn("/trace", result.summary)
        self.assertIn("测试查询", result.trace_markdown)
        self.assertIn("示例页面", result.trace_markdown)
        self.assertIn(
            "https://example.com/article",
            result.trace_markdown,
        )
        self.assertNotIn("SECRET-BODY", result.trace_markdown)
        self.assertNotIn("Authorization", result.trace_markdown)

    def test_web_query_creates_fresh_engine_per_request(self) -> None:
        first = FakeAgentEngine(
            AgentTurnResult(final_text="第一答", events=())
        )
        second = FakeAgentEngine(
            AgentTurnResult(final_text="第二答", events=())
        )

        with patch(
            "tuneagent.ui.service.create_web_agent_engine",
            side_effect=[first, second],
        ) as factory:
            result_one = run_web_query("问题一")
            result_two = run_web_query("问题二")

        self.assertEqual(factory.call_count, 2)
        self.assertEqual(result_one.final_answer, "第一答")
        self.assertEqual(result_two.final_answer, "第二答")
        self.assertEqual(first.requests, ["问题一"])
        self.assertEqual(second.requests, ["问题二"])

    def test_web_query_without_trace_is_explicit(self) -> None:
        engine = FakeAgentEngine(
            AgentTurnResult(final_text="离线回答", events=())
        )

        result = run_web_query("测试问题", engine=engine)  # type: ignore[arg-type]

        self.assertEqual(result.final_answer, "离线回答")
        self.assertEqual(result.summary, "")
        self.assertEqual(result.trace_markdown, "暂无检索过程")

    def test_web_query_empty_input_and_failure_are_friendly(self) -> None:
        empty = run_web_query("   ")
        self.assertIn("请输入", empty.final_answer)
        self.assertEqual(empty.trace_markdown, "暂无检索过程")

        failing = FakeAgentEngine(ValueError("boom"))
        result = run_web_query("测试问题", engine=failing)  # type: ignore[arg-type]
        self.assertIn("无法完成检索", result.final_answer)
        self.assertEqual(result.trace_markdown, "暂无检索过程")

    def test_gradio_accordion_is_collapsed_by_default(self) -> None:
        import gradio as gr

        from run_ui import build_demo  # noqa: E402

        demo = build_demo()
        accordions = [
            block
            for block in demo.blocks.values()
            if isinstance(block, gr.Accordion)
        ]
        self.assertEqual(len(accordions), 1)
        self.assertEqual(accordions[0].label, "查看检索过程")
        self.assertFalse(accordions[0].open)

        source = (SCRIPTS_DIR / "run_ui.py").read_text(encoding="utf-8")
        self.assertIn(
            'gr.Accordion("查看检索过程", open=False)',
            source,
        )


if __name__ == "__main__":
    unittest.main()
