from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine, _safe_history_window
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import (
    AllModelsFailedError,
    LLMClientError,
    LLMCompletion,
    ToolCall,
)
from tuneagent.agent.research import AgentLimits
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.platforms.web_search import SearchResults

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _tool_call(name: str, arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=f"{name}-call",
        name=name,
        arguments_json=json.dumps(arguments, ensure_ascii=False),
    )


def _completion(
    content: str = "",
    *calls: ToolCall,
) -> LLMCompletion:
    return LLMCompletion(
        content=content,
        tool_calls=tuple(calls),
        model_name="deepseek-flash",
    )


def _search_results(
    url: str,
    *,
    snippet: str = "示例摘要",
) -> SearchResults:
    return SearchResults(
        [
            {
                "title": "示例来源",
                "url": url,
                "snippet": snippet,
                "published": "",
                "source": "tavily",
                "sources": ["tavily"],
            }
        ],
        {
            "tavily": {
                "label": "Tavily",
                "status": "success",
                "count": 1,
                "error": "",
                "error_type": "",
            }
        },
    )


def _structured_search_results(
    items: list[tuple[str, str, str]],
) -> SearchResults:
    return SearchResults(
        [
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "published": "",
                "source": "tavily",
                "sources": ["tavily"],
            }
            for title, url, snippet in items
        ],
        {
            "tavily": {
                "label": "Tavily",
                "status": "success",
                "count": len(items),
                "error": "",
                "error_type": "",
            }
        },
    )


class SequenceLLM:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls = 0
        self.tools_seen: list[list[dict[str, Any]]] = []
        self.messages_seen: list[list[dict[str, Any]]] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek-flash")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del on_switch
        self.calls += 1
        self.tools_seen.append(list(tools))
        self.messages_seen.append(list(messages))
        return self.handler(self.calls, messages, tools)


class RuntimeGuardTests(unittest.TestCase):
    def _engine(self, llm: SequenceLLM) -> AgentEngine:
        return AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )

    def test_web_intent_gate_forces_one_search(self) -> None:
        def handler(call_number, messages, tools):
            del tools
            if call_number == 1:
                return _completion("我直接凭记忆回答。")
            if call_number == 2:
                self.assertIn(
                    "必须先调用 web_search",
                    str(messages[-1]["content"]),
                )
                return _completion(
                    "",
                    _tool_call("web_search", {"query": "最新资料"}),
                )
            return _completion("来源：https://example.com/current")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        events = []
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(
                _search_results("https://example.com/current"),
                "",
            ),
        ):
            result = engine.run_turn(
                "查一下最新资料",
                event_sink=events.append,
            )

        self.assertTrue(result.web_gate_triggered)
        self.assertFalse(result.gate_defied)
        self.assertEqual(result.grounding_violations, ())
        self.assertEqual(llm.calls, 3)
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and "意图门" in event.message
                for event in events
            )
        )

    def test_gate_is_enforced_once_then_marks_defied(self) -> None:
        llm = SequenceLLM(
            lambda call_number, messages, tools: _completion(
                f"第 {call_number} 次无检索回答"
            )
        )
        engine = self._engine(llm)

        result = engine.run_turn("最近发生了什么")

        self.assertEqual(llm.calls, 2)
        self.assertTrue(result.web_gate_triggered)
        self.assertTrue(result.gate_defied)
        self.assertIn(
            "注意：本回答未执行联网检索，可能不含最新信息",
            result.final_text,
        )

    def test_grounding_repairs_invalid_url_once(self) -> None:
        def handler(call_number, messages, tools):
            if call_number == 1:
                return _completion("参考 https://evil.example/source")
            self.assertEqual(tools, [])
            self.assertIn(
                "ungrounded_url: https://evil.example/source",
                str(messages[-1]["content"]),
            )
            return _completion("没有可核验来源。")

        llm = SequenceLLM(handler)
        result = self._engine(llm).run_turn("请总结这个知识点")

        self.assertEqual(llm.calls, 2)
        self.assertEqual(llm.tools_seen[1], [])
        self.assertEqual(result.final_text, "没有可核验来源。")
        self.assertEqual(result.grounding_violations, ())

    def test_grounding_repair_prompt_requires_preserving_candidates(
        self,
    ) -> None:
        source_url = "https://example.com/source"

        def handler(call_number, messages, tools):
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call("web_search", {"query": "城市候选资料"}),
                )
            if call_number == 2:
                return _completion(
                    "成都。来源：https://evil.example/source"
                )
            self.assertEqual(tools, [])
            prompt = str(messages[-1]["content"])
            self.assertIn("保留候选", prompt)
            self.assertIn("必须原样保留，不得删除", prompt)
            self.assertIn("等价 URL 替换", prompt)
            self.assertIn("成都", prompt)
            return _completion(f"成都。来源：{source_url}")

        llm = SequenceLLM(handler)
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(_search_results(source_url), ""),
        ):
            result = self._engine(llm).run_turn("查一下城市候选")

        self.assertEqual(llm.calls, 3)
        self.assertEqual(result.final_text, f"成都。来源：{source_url}")
        self.assertEqual(result.grounding_violations, ())

    def test_grounding_warns_when_repair_still_invalid(self) -> None:
        llm = SequenceLLM(
            lambda call_number, messages, tools: _completion(
                "参考 https://evil.example/source"
            )
        )
        result = self._engine(llm).run_turn("请总结这个知识点")

        self.assertEqual(llm.calls, 2)
        self.assertNotIn("证据校验警告：", result.final_text)
        self.assertNotIn("https://evil.example/source", result.final_text)
        self.assertIn("来源链接未能核实", result.final_text)
        self.assertEqual(
            result.grounding_violations,
            ("ungrounded_url: https://evil.example/source",),
        )

    def test_previous_session_tool_url_is_allowed(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call("web_search", {"query": "资料"}),
                )
            if call_number == 2:
                return _completion(
                    "来源：https://example.com/prior-session"
                )
            del tools
            return _completion(
                "再次引用：https://example.com/prior-session"
            )

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(
                _search_results("https://example.com/prior-session"),
                "",
            ),
        ):
            first = engine.run_turn("搜索资料")
            second = engine.run_turn("请再次总结这个来源")

        self.assertEqual(first.grounding_violations, ())
        self.assertEqual(second.grounding_violations, ())
        self.assertEqual(llm.calls, 3)

    def test_answer_without_url_gets_tool_source_appendix(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call("web_search", {"query": "资料来源"}),
                )
            return _completion("已根据资料完成总结。")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        source_url = "https://example.com/source"
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(_search_results(source_url), ""),
        ):
            result = engine.run_turn("搜索资料")

        self.assertIn("工具返回的来源：", result.final_text)
        self.assertIn(source_url, result.final_text)
        self.assertEqual(result.grounding_violations, ())

    def test_search_candidate_number_survives_fetch_403(self) -> None:
        source_url = "https://example.com/statistics"
        candidate_snippet = "截至2025年，该地区登记数量为12,345。"

        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_search",
                        {"query": "最新登记数量"},
                    ),
                )
            if call_number == 2:
                return _completion(
                    "",
                    _tool_call(
                        "web_fetch",
                        {"url": source_url},
                    ),
                )
            del tools
            return _completion("无法确定确切数字，主页正文未能访问。")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(
                _search_results(source_url, snippet=candidate_snippet),
                "",
            ),
        ), patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            return_value=(None, "HTTPError: 403 Forbidden"),
        ):
            result = engine.run_turn("请查询最新的登记数量是多少")

        self.assertEqual(result.final_text.splitlines()[0], "12,345")
        self.assertIn("12,345", result.final_text)
        self.assertIn("证据边界", result.final_text)
        self.assertIn(source_url, result.final_text)
        self.assertNotIn("无法确定", result.final_text)
        self.assertEqual(result.grounding_violations, ())
        self.assertEqual(llm.calls, 3)

    def test_supported_candidate_answer_survives_date_caveat(self) -> None:
        profile_url = "https://example.com/profile"
        stats_url = "https://example.com/answer-stats"
        dictionary_url = "https://example.com/dictionary"
        model_answer = (
            "21,477（另有 21,526、21,532 等候选）。\n\n"
            "无法核实精确日期，无法确认 2017-08-19 的快照。"
        )
        search_results = _structured_search_results(
            [
                (
                    "示例账号资料",
                    profile_url,
                    "示例账号累计回答数为 21,477；页面标注日期 "
                    "2017-08-19；粉丝数 90.4 万。",
                ),
                (
                    "示例账号候选统计",
                    stats_url,
                    "示例账号的回答数为 21,526；另一处资料给出 21,532。",
                ),
                (
                    "字（汉语文字）_汉语字典",
                    dictionary_url,
                    "赵（zhào）字释义：相关条目编号 19，"
                    "关注者 90.4 万。",
                ),
            ]
        )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_search",
                        {"query": "示例账号 回答数"},
                    ),
                )
            return _completion(model_answer)

        llm = SequenceLLM(handler)
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(search_results, ""),
        ):
            result = self._engine(llm).run_turn(
                "请核查示例账号的回答数"
            )

        first_line = result.final_text.splitlines()[0]
        self.assertEqual(
            first_line,
            "21,477（另有 21,526、21,532 等候选）。",
        )
        self.assertIn("无法核实精确日期", result.final_text)
        self.assertNotIn("主要候选：", result.final_text)
        self.assertNotIn("19", first_line)
        self.assertNotIn("90.4", first_line)
        self.assertNotIn("汉语字典", first_line)
        self.assertIn(profile_url, result.final_text)
        self.assertEqual(result.grounding_violations, ())
        self.assertEqual(llm.calls, 2)

    def test_complete_refusal_without_candidate_still_gets_fallback(
        self,
    ) -> None:
        profile_url = "https://example.com/profile"
        stats_url = "https://example.com/answer-stats"
        dictionary_url = "https://example.com/dictionary"
        search_results = _structured_search_results(
            [
                (
                    "示例账号资料",
                    profile_url,
                    "示例账号累计回答数为 21,477；页面标注日期 "
                    "2017-08-19；粉丝数 90.4 万。",
                ),
                (
                    "示例账号候选统计",
                    stats_url,
                    "示例账号的回答数为 21,526；另一处资料给出 21,532。",
                ),
                (
                    "字（汉语文字）_汉语字典",
                    dictionary_url,
                    "赵（zhào）字释义：相关条目编号 19，"
                    "关注者 90.4 万。",
                ),
            ]
        )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_search",
                        {"query": "示例账号 回答数"},
                    ),
                )
            return _completion(
                "无法确认确切回答数，现有资料不足以给出答案。"
            )

        llm = SequenceLLM(handler)
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(search_results, ""),
        ):
            result = self._engine(llm).run_turn(
                "请核查示例账号的回答数"
            )

        candidate_block = result.final_text.split(
            "证据边界：",
            maxsplit=1,
        )[0]
        self.assertIn("21,477", candidate_block)
        self.assertNotIn("19", candidate_block)
        self.assertNotIn("90.4", candidate_block)
        self.assertNotIn("汉语字典", candidate_block)
        self.assertIn("证据边界", result.final_text)
        self.assertEqual(result.grounding_violations, ())
        self.assertEqual(llm.calls, 2)

    def test_undergraduate_status_does_not_become_no_degree(self) -> None:
        llm = SequenceLLM(
            lambda call_number, messages, tools: _completion(
                "该人物没有学士学位。"
            )
        )
        result = self._engine(llm).run_turn(
            "该人物目前大一在读，应如何表述其学历状态？"
        )

        self.assertIn("本科在读（学士阶段）", result.final_text)
        self.assertNotIn("没有学士学位", result.final_text)
        self.assertEqual(result.grounding_violations, ())

    def test_rate_limit_uses_existing_results_without_offline_fallback(
        self,
    ) -> None:
        source_url = "https://example.com/rate-limit"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_search",
                        {"query": "最新资料"},
                    ),
                )
            raise AllModelsFailedError(
                [
                    "harness-bench 请求失败（HTTP 429 / RateLimitError）："
                    "当前题目达到模型调用上限"
                ],
                status_codes=(429,),
            )

        llm = SequenceLLM(handler)
        events = []
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(_search_results(source_url), ""),
        ):
            result = self._engine(llm).run_turn(
                "查询最新资料",
                event_sink=events.append,
            )

        self.assertEqual(llm.calls, 2)
        self.assertIn("使用已有工具结果收尾", result.final_text)
        self.assertIn("未读取正文", result.final_text)
        self.assertIn(source_url, result.final_text)
        self.assertFalse(
            any(
                event.kind == EventKind.OFFLINE_FALLBACK
                for event in events
            )
        )
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and event.data.get("rate_limited") is True
                for event in events
            )
        )

    def test_rate_limit_during_reserved_finalization_uses_results(
        self,
    ) -> None:
        source_url = "https://example.com/final-rate-limit"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_search",
                        {"query": "最新资料"},
                    ),
                )
            raise AllModelsFailedError(
                ["harness-bench 请求失败（HTTP 429 / RateLimitError）"],
                status_codes=(429,),
            )

        llm = SequenceLLM(handler)
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=AgentLimits(
                max_tool_rounds=2,
                reserve_final_model_call=True,
            ),
        )
        events = []
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(_search_results(source_url), ""),
        ):
            result = engine.run_turn(
                "查询最新资料",
                event_sink=events.append,
            )

        self.assertEqual(llm.calls, 2)
        self.assertIn(source_url, result.final_text)
        self.assertFalse(
            any(
                event.kind == EventKind.OFFLINE_FALLBACK
                for event in events
            )
        )
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and event.data.get("rate_limited") is True
                for event in events
            )
        )

    def test_media_assets_are_traced_and_grounding_uses_all_candidates(
        self,
    ) -> None:
        verified_url = "https://cdn.example/verified.gif"
        candidate_url = "https://cdn.example/candidate.gif"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call(
                        "web_fetch",
                        {"url": "https://example.com/gallery"},
                    ),
                )
            return _completion(f"候选图片：{candidate_url}")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        fetched = {
            "ok": True,
            "url": "https://example.com/gallery",
            "final_url": "https://example.com/gallery",
            "title": "GIF gallery",
            "content": "这是一个包含 GIF 候选的足够长页面正文。" * 8,
            "truncated": False,
            "content_type": "text/html",
            "renderer": "static",
            "metadata": {},
            "assets": [
                {
                    "url": verified_url,
                    "media_type": "image/gif",
                    "verified": True,
                },
                {
                    "url": candidate_url,
                    "media_type": "image/gif",
                    "verified": False,
                },
            ],
            "verified_asset_urls": [verified_url],
            "artifact": None,
        }
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            return_value=(fetched, ""),
        ) as fetch_mock:
            result = engine.run_turn("给我一个 GIF 图片链接")

        fetch_mock.assert_called_once_with(
            "https://example.com/gallery",
            8000,
            media_intent=True,
        )
        fetch_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        )
        self.assertEqual(fetch_step["renderer"], "static")
        self.assertEqual(fetch_step["media_candidate_count"], 2)
        self.assertEqual(fetch_step["verified_media_count"], 1)
        self.assertEqual(
            fetch_step["asset_urls"],
            [verified_url, candidate_url],
        )
        self.assertEqual(fetch_step["verified_asset_urls"], [verified_url])
        self.assertEqual(result.grounding_violations, ())
        stop = next(
            step
            for step in result.research_trace
            if step.get("type") == "stop"
        )
        self.assertEqual(stop["valid_content_count"], 1)
        self.assertEqual(stop["valid_artifact_count"], 1)

    def test_direct_media_counts_as_artifact_evidence_not_body(self) -> None:
        media_url = "https://cdn.example/direct.gif"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    "",
                    _tool_call("web_fetch", {"url": media_url}),
                )
            return _completion(f"已验证 GIF：{media_url}")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        fetched = {
            "ok": True,
            "url": media_url,
            "final_url": media_url,
            "title": "",
            "content": "",
            "truncated": False,
            "content_type": "image/gif",
            "renderer": "static",
            "metadata": {},
            "assets": [
                {
                    "url": media_url,
                    "media_type": "image/gif",
                    "verified": True,
                }
            ],
            "verified_asset_urls": [media_url],
            "artifact": {
                "type": "media",
                "url": media_url,
                "media_type": "image/gif",
                "verified": True,
            },
        }
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            return_value=(fetched, ""),
        ):
            result = engine.run_turn("直接打开这个 GIF")

        stop = next(
            step
            for step in result.research_trace
            if step.get("type") == "stop"
        )
        self.assertEqual(stop["valid_content_count"], 0)
        self.assertEqual(stop["valid_artifact_count"], 1)
        self.assertEqual(result.grounding_violations, ())


class HistoryRecoveryTests(unittest.TestCase):
    @staticmethod
    def _engine(llm: SequenceLLM) -> AgentEngine:
        return AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )

    @staticmethod
    def _tool_turn(turn: int, tool_count: int = 3) -> list[dict[str, Any]]:
        call_ids = [f"call-{turn}-{index}" for index in range(tool_count)]
        return [
            {"role": "user", "content": f"问题 {turn}"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "web_search", "arguments": "{}"},
                    }
                    for call_id in call_ids
                ],
            },
            *[
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": '{"ok": true}',
                }
                for call_id in call_ids
            ],
            {"role": "assistant", "content": f"回答 {turn}"},
        ]

    def assert_tool_groups_valid(self, messages: list[dict[str, Any]]) -> None:
        open_ids: set[str] = set()
        for message in messages[1:]:
            role = message.get("role")
            if role == "tool":
                self.assertTrue(open_ids, "tool message has no assistant parent")
                call_id = str(message.get("tool_call_id") or "")
                self.assertIn(call_id, open_ids)
                open_ids.remove(call_id)
                continue
            self.assertFalse(open_ids, "assistant tool group is incomplete")
            if role == "assistant" and message.get("tool_calls"):
                open_ids = {
                    str(call["id"])
                    for call in message["tool_calls"]
                }
        self.assertFalse(open_ids, "assistant tool group is incomplete")

    def test_safe_window_does_not_cut_middle_of_tool_group(self) -> None:
        messages = [{"role": "system", "content": "system"}]
        for turn in range(8):
            messages.extend(self._tool_turn(turn))
        self.assertGreater(len(messages), 40)

        trimmed = _safe_history_window(messages, max_messages=40)

        self.assertEqual(trimmed[0]["role"], "system")
        self.assertNotEqual(trimmed[1]["role"], "tool")
        self.assert_tool_groups_valid(trimmed)

    def test_trim_history_keeps_tool_groups_atomic(self) -> None:
        messages = [{"role": "system", "content": "system"}]
        for turn in range(8):
            messages.extend(self._tool_turn(turn))
        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        engine.messages = messages

        engine._trim_history()

        self.assertLessEqual(len(engine.messages), 40)
        self.assertEqual(engine.messages[0]["role"], "system")
        self.assertNotEqual(engine.messages[1]["role"], "tool")
        self.assert_tool_groups_valid(engine.messages)

    def test_safe_window_drops_orphan_tool_and_incomplete_parent(self) -> None:
        messages = [
            {"role": "system", "content": "system"},
            {"role": "tool", "tool_call_id": "orphan", "content": "bad"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "missing-a", "type": "function"},
                    {"id": "missing-b", "type": "function"},
                ],
            },
            {"role": "tool", "tool_call_id": "missing-a", "content": "{}"},
            {"role": "user", "content": "当前问题"},
        ]

        trimmed = _safe_history_window(messages, max_messages=40)

        self.assertEqual(
            trimmed,
            [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "当前问题"},
            ],
        )
        self.assert_tool_groups_valid(trimmed)

    def test_bad_request_rebuild_retries_once_and_succeeds(self) -> None:
        def handler(call_number, messages, tools):
            del tools
            if call_number == 1:
                raise LLMClientError(
                    "deepseek-flash 请求失败（HTTP 400 / BadRequestError）："
                    "messages: tool_call_id is missing",
                    status_code=400,
                    error_type="BadRequestError",
                )
            return _completion("重建后成功。")

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        engine.messages.extend(
            [
                {"role": "tool", "tool_call_id": "orphan", "content": "bad"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "missing", "type": "function"}],
                },
            ]
        )
        events = []

        result = engine.run_turn("请总结", event_sink=events.append)

        self.assertEqual(llm.calls, 2)
        self.assertEqual(result.final_text, "重建后成功。")
        self.assertNotIn(
            "tool",
            [message.get("role") for message in engine.messages],
        )
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and event.data.get("bad_request_recovery") is True
                for event in events
            )
        )

    def test_bad_request_retry_failure_falls_back_with_detail(self) -> None:
        detail = "messages[3]: tool_call_id is missing"

        def handler(call_number, messages, tools):
            del call_number, messages, tools
            raise LLMClientError(
                f"deepseek-flash 请求失败（HTTP 400 / BadRequestError）：{detail}",
                status_code=400,
                error_type="BadRequestError",
            )

        llm = SequenceLLM(handler)
        engine = self._engine(llm)
        events = []

        result = engine.run_turn("国风 按热度 前3", event_sink=events.append)

        self.assertEqual(llm.calls, 2)
        self.assertIn("最终 Top 3", result.final_text)
        fallback_messages = [
            event.message
            for event in events
            if event.kind == EventKind.OFFLINE_FALLBACK
        ]
        self.assertTrue(fallback_messages)
        self.assertIn(detail, fallback_messages[0])


if __name__ == "__main__":
    unittest.main()
