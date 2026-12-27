from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_web_fetch import FakeResponse
from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.llm_client import LLMCompletion
from tuneagent.agent.playbook_registry import (
    build_system_prompt,
    select_site_guides,
)
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.harness import HARNESS_AGENT_LIMITS
from tuneagent.platforms import web_fetch
from tuneagent.platforms.structured_data import summarize_structured_payload

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class StructuredDataSummaryTests(unittest.TestCase):
    def test_summarizes_nested_list_and_detects_sorting(self) -> None:
        payload = {
            "data": {
                "answers": [
                    {"id": 1, "voteup_count": 100, "comment_count": 5},
                    {"id": 2, "voteup_count": 50, "comment_count": 8},
                    {"id": 3, "voteup_count": 10, "comment_count": 2},
                ]
            }
        }
        summary = summarize_structured_payload(
            json.dumps(payload),
            "application/json",
        )
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary["root_type"], "object")
        arrays = summary["arrays"]
        self.assertEqual(arrays[0]["path"], "data.answers")
        self.assertEqual(arrays[0]["count"], 3)
        self.assertIn("voteup_count", arrays[0]["sorted_descending_fields"])
        self.assertNotIn("voteup_count", arrays[0]["sorted_ascending_fields"])

    def test_summarizes_unsorted_list_without_claiming_sort(self) -> None:
        payload = [
            {"score": 10},
            {"score": 30},
            {"score": 20},
        ]
        summary = summarize_structured_payload(json.dumps(payload))
        assert summary is not None
        self.assertEqual(summary["root_type"], "list")
        item = summary["arrays"][0]
        self.assertNotIn("score", item["sorted_descending_fields"])
        self.assertNotIn("score", item["sorted_ascending_fields"])

    def test_non_json_returns_none(self) -> None:
        self.assertIsNone(
            summarize_structured_payload("<html><body>text</body></html>")
        )
        self.assertIsNone(summarize_structured_payload("not json"))

    def test_boolean_values_are_not_treated_as_numeric(self) -> None:
        payload = [{"flag": True}, {"flag": False}]
        summary = summarize_structured_payload(json.dumps(payload))
        assert summary is not None
        self.assertEqual(summary["arrays"][0]["numeric_fields"], {})

    def test_fetch_web_safe_attaches_structured_summary(self) -> None:
        payload = {
            "data": {
                "items": [
                    {"id": 1, "views": 20},
                    {"id": 2, "views": 10},
                ]
            }
        }
        response = FakeResponse(
            json.dumps(payload).encode("utf-8"),
            "application/json",
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/api/items"
            )
        self.assertEqual(error, "")
        assert result is not None
        summary = result["metadata"]["structured_data_summary"]
        self.assertEqual(summary["root_type"], "object")
        self.assertEqual(summary["arrays"][0]["path"], "data.items")

    def test_truncated_json_still_gets_structured_summary(self) -> None:
        payload = {
            "data": {
                "items": [
                    {
                        "id": index,
                        "views": 100 - index,
                        "description": "内容" * 80,
                    }
                    for index in range(5)
                ]
            }
        }
        response = FakeResponse(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=response,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/api/items",
                max_chars=120,
            )
        self.assertEqual(error, "")
        assert result is not None
        self.assertTrue(result["truncated"])
        summary = result["metadata"]["structured_data_summary"]
        self.assertEqual(summary["arrays"][0]["path"], "data.items")
        self.assertIn(
            "views",
            summary["arrays"][0]["sorted_descending_fields"],
        )


class GroundingSanitizerTests(unittest.TestCase):
    def test_removes_encoded_url_fragments_from_markdown_and_bare_links(self) -> None:
        from tuneagent.agent.engine import AgentEngine

        raw_url = (
            "https://www.zhihu.com/api/v4/members/demo/answers"
            "?include=data%5B*%5D.voteup_count&limit=10"
        )
        violated = "https://www.zhihu.com/api/v4/members/demo/answers?include=data%5B"
        text = (
            f"参考 [接口]({raw_url}) 以及 {raw_url}"
        )
        cleaned = AgentEngine._sanitize_ungrounded_output(
            text,
            (f"ungrounded_url: {violated}",),
        )
        self.assertIn("（来源链接未能核实）", cleaned)
        self.assertNotIn("voteup_count", cleaned)
        self.assertNotIn("data%5B", cleaned)
        self.assertNotIn("ungrounded_url", cleaned)


class SiteGuideProgressiveDisclosureTests(unittest.TestCase):
    def test_site_guide_selected_from_platform_mention(self) -> None:
        guides = select_site_guides("请查询知乎账号的主页信息")
        self.assertEqual(len(guides), 1)
        self.assertEqual(guides[0].playbook_id, "site:zhihu")
        self.assertIn("排序参数", guides[0].content)
        prompt, active = build_system_prompt(
            "请查询知乎某账号获赞最高的回答涉及什么领域？"
        )
        self.assertIn("entity_ranking", active)
        self.assertIn("按需加载的站点说明", prompt)
        self.assertIn("知乎公开资料访问说明", prompt)

    def test_no_site_guide_for_generic_question(self) -> None:
        self.assertEqual(select_site_guides("请介绍一座桥的历史"), ())
        prompt, active = build_system_prompt("请统计某列表数量")
        self.assertNotIn("按需加载的站点说明", prompt)
        self.assertEqual(active, ("web_research", "counting_lists"))

    def test_engine_records_active_site_guides(self) -> None:
        class NoToolLLM:
            @property
            def current_model(self):
                return SimpleNamespace(name="fake")

            def has_any_api_key(self) -> bool:
                return True

            def complete(self, messages, tools, *, on_switch=None):
                del messages, tools, on_switch
                return LLMCompletion(
                    content="已完成",
                    tool_calls=(),
                    model_name="fake",
                )

        engine = AgentEngine(
            NoToolLLM(),
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=HARNESS_AGENT_LIMITS,
        )
        result = engine.run_turn("请查询抖音某博主主页公开标注的信息")
        self.assertEqual(result.active_site_guides, ("site:douyin",))
        self.assertIn("抖音公开资料访问说明", engine.messages[0]["content"])


class AuthenticatedBrowserFallbackTests(unittest.TestCase):
    def test_login_wall_with_configured_auth_tries_playwright(self) -> None:
        static_login = FakeResponse(
            b"<html><body><p>\xe8\xaf\xb7\xe5\x85\x88\xe7\x99\xbb\xe5\xbd\x95"
            b"\xe5\x90\x8e\xe6\x9f\xa5\xe7\x9c\x8b</p></body></html>",
            "text/html; charset=utf-8",
        )
        rendered_html = (
            "<html><body><article><h1>Profile</h1><p>"
            + "公开可见的主页资料内容" * 20
            + "</p></article></body></html>"
        )

        def fake_render(url, *, playwright_factory=None, final_url_sink=None):
            del url, playwright_factory
            if final_url_sink is not None:
                final_url_sink("https://example.com/profile")
            return rendered_html

        profile = SimpleNamespace(platform="example")
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch(
                "tuneagent.platforms.web_fetch._browser_fallback_enabled",
                return_value=True,
            ),
            patch(
                "tuneagent.platforms.web_fetch.current_web_auth_profile",
                return_value=profile,
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=static_login,
            ),
            patch(
                "tuneagent.platforms.web_fetch._render_with_playwright",
                side_effect=fake_render,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/profile"
            )
        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["renderer"], "playwright")
        self.assertIn("公开可见的主页资料内容", result["content"])

    def test_login_wall_without_auth_still_returns_access_boundary(self) -> None:
        static_login = FakeResponse(
            b"<html><body><p>\xe8\xaf\xb7\xe5\x85\x88\xe7\x99\xbb\xe5\xbd\x95"
            b"\xe5\x90\x8e\xe6\x9f\xa5\xe7\x9c\x8b</p></body></html>",
            "text/html; charset=utf-8",
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch(
                "tuneagent.platforms.web_fetch.current_web_auth_profile",
                return_value=None,
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=static_login,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/profile"
            )
        self.assertIsNone(result)
        self.assertIn("登录", error)


if __name__ == "__main__":
    unittest.main()
