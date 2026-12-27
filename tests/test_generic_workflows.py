from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.research import AgentLimits, WebResearchState
from tuneagent.agent.tool_executor import MusicToolExecutor

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PAGE_BODY = "这是列表页的公开正文内容，包含日期与条目信息。" * 4


class _BatchFetchLLM:
    def __init__(
        self,
        urls: list[str],
        max_pages: int = 4,
        *,
        as_comma_url: bool = False,
    ) -> None:
        self.urls = urls
        self.max_pages = max_pages
        self.as_comma_url = as_comma_url
        self.calls = 0
        self.tool_result: dict | None = None

    @property
    def current_model(self):
        return SimpleNamespace(name="fake")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None, timeout=None):
        del tools, on_switch, timeout
        self.calls += 1
        if self.calls == 1:
            arguments: dict[str, object] = {"max_chars": self.max_pages}
            if self.as_comma_url:
                arguments["url"] = ",".join(self.urls)
            else:
                arguments["urls"] = self.urls
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="batch-1",
                        name="web_fetch",
                        arguments_json=json.dumps(arguments),
                    ),
                ),
                model_name="fake",
            )
        for message in reversed(messages):
            if message.get("role") == "tool":
                self.tool_result = json.loads(message["content"])
                break
        return LLMCompletion(
            content="已完成批量读取。",
            tool_calls=(),
            model_name="fake",
        )


class BatchPaginationFetchTests(unittest.TestCase):
    def test_web_fetch_urls_batch_returns_pages_in_one_tool_round(self) -> None:
        urls = [
            "https://example.com/list1.htm",
            "https://example.com/list2.htm",
            "https://example.com/list3.htm",
        ]

        def fake_fetch(url: str, max_chars: int):
            del max_chars
            return (
                {
                    "ok": True,
                    "url": url,
                    "final_url": url,
                    "title": f"Title {url.rsplit('/', 1)[-1]}",
                    "content": PAGE_BODY,
                    "truncated": False,
                    "content_type": "text/html",
                    "renderer": "static",
                    "metadata": {},
                    "assets": [],
                    "verified_asset_urls": [],
                    "artifact": None,
                },
                "",
            )

        llm = _BatchFetchLLM(urls)
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=AgentLimits(
                max_tool_rounds=4,
                max_web_fetches=4,
                max_turn_seconds=30,
            ),
        )
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            side_effect=fake_fetch,
        ):
            result = engine.run_turn("请读取这些列表页并回答")
        self.assertEqual(llm.calls, 2)
        assert llm.tool_result is not None
        payload = llm.tool_result
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["batch"])
        self.assertEqual(payload["metadata"]["page_count"], 3)
        self.assertEqual(payload["metadata"]["success_count"], 3)
        self.assertEqual(len(payload["pages"]), 3)
        for index, url in enumerate(urls, start=1):
            self.assertIn(url, payload["content"])
            self.assertTrue(payload["pages"][index - 1]["ok"])
        fetch_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        self.assertEqual(len(fetch_steps), 3)

    def test_comma_separated_web_fetch_url_is_normalized_to_batch(self) -> None:
        urls = [
            "https://example.com/list1.htm",
            "https://example.com/list2.htm",
        ]

        def fake_fetch(url: str, max_chars: int):
            del max_chars
            return (
                {
                    "ok": True,
                    "url": url,
                    "final_url": url,
                    "title": "Title",
                    "content": PAGE_BODY,
                    "truncated": False,
                    "content_type": "text/html",
                    "renderer": "static",
                    "metadata": {},
                    "assets": [],
                    "verified_asset_urls": [],
                    "artifact": None,
                },
                "",
            )

        llm = _BatchFetchLLM(urls, as_comma_url=True)
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=AgentLimits(
                max_tool_rounds=4,
                max_web_fetches=4,
                max_turn_seconds=30,
            ),
        )
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            side_effect=fake_fetch,
        ):
            engine.run_turn("请读取这些列表页并回答")
        assert llm.tool_result is not None
        payload = llm.tool_result
        self.assertTrue(payload["batch"])
        self.assertEqual(payload["metadata"]["success_count"], 2)
        self.assertEqual(len(payload["pages"]), 2)

    def test_batch_respects_fetch_budget_per_page(self) -> None:
        urls = [
            "https://example.com/list1.htm",
            "https://example.com/list2.htm",
        ]

        def fake_fetch(url: str, max_chars: int):
            del max_chars
            return (
                {
                    "ok": True,
                    "url": url,
                    "final_url": url,
                    "title": "Title",
                    "content": PAGE_BODY,
                    "truncated": False,
                    "content_type": "text/html",
                    "renderer": "static",
                    "metadata": {},
                    "assets": [],
                    "verified_asset_urls": [],
                    "artifact": None,
                },
                "",
            )

        llm = _BatchFetchLLM(urls)
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=AgentLimits(
                max_tool_rounds=4,
                max_web_fetches=1,
                max_turn_seconds=30,
            ),
        )
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            side_effect=fake_fetch,
        ):
            engine.run_turn("请读取这些列表页并回答")
        assert llm.tool_result is not None
        payload = llm.tool_result
        self.assertEqual(payload["metadata"]["success_count"], 1)
        self.assertEqual(payload["pages"][0]["ok"], True)
        self.assertEqual(payload["pages"][1]["ok"], False)
        self.assertEqual(payload["pages"][1]["blocked"], "max_fetches")


class SourcePeriodFilterTests(unittest.TestCase):
    def _state(self) -> WebResearchState:
        return WebResearchState(
            limits=AgentLimits(max_turn_seconds=30),
            goal="查找 @TargetArchive 在 2026年11月 的官方榜单",
        )

    def test_old_published_social_and_off_month_sources_not_key(self) -> None:
        state = self._state()
        results = [
            {
                "title": "TargetArchive 2026年11月榜单",
                "snippet": "TargetArchive 相关公告",
                "url": "https://official.example/2026/11/report",
                "authority_tier": "official",
                "published": "2026-11-20",
            },
            {
                "title": "TargetArchive 2026年11月榜单",
                "snippet": "TargetArchive 相关公告",
                "url": "https://old.example/old-report",
                "authority_tier": "official",
                "published": "2023-05-01",
            },
            {
                "title": "TargetArchive 2026年11月榜单",
                "snippet": "TargetArchive 相关公告",
                "url": "https://offmonth.example/report",
                "authority_tier": "official",
                "published": "2026-12-01",
            },
            {
                "title": "TargetArchive 2026年11月榜单",
                "snippet": "TargetArchive 相关公告",
                "url": "https://m.weibo.cn/status/123456",
                "authority_tier": "official",
                "published": "2026-11-20",
            },
        ]
        state.observe_search_results(results, query="TargetArchive 2026年11月")
        self.assertIn(
            "https://official.example/2026/11/report",
            state.key_source_urls,
        )
        self.assertNotIn("https://old.example/old-report", state.key_source_urls)
        self.assertNotIn("https://offmonth.example/report", state.key_source_urls)
        self.assertNotIn(
            "https://m.weibo.cn/status/123456",
            state.key_source_urls,
        )

    def test_undated_source_keeps_existing_key_source_behavior(self) -> None:
        state = self._state()
        state.observe_search_results(
            [
                {
                    "title": "TargetArchive 官方公告",
                    "snippet": "TargetArchive 相关公告",
                    "url": "https://official.example/report",
                    "authority_tier": "official",
                }
            ],
            query="TargetArchive 2026年11月",
        )
        self.assertIn(
            "https://official.example/report",
            state.key_source_urls,
        )


class CandidatePriorityPlaybookTests(unittest.TestCase):
    def test_candidate_priority_playbooks_require_candidates_over_refusal(self) -> None:
        from tuneagent.agent.playbook_registry import (
            base_system_prompt,
            load_playbook,
        )

        combined = (
            base_system_prompt()
            + "\n"
            + load_playbook("entity_ranking").content
        )
        self.assertIn("不得写成“没有", combined)
        self.assertIn("任何候选", combined)
        self.assertIn("不得回答为“没有取得", combined)
        self.assertIn("第三方标注", combined)


if __name__ == "__main__":
    unittest.main()
