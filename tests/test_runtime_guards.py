from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine, _safe_history_window
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import LLMClientError, LLMCompletion, ToolCall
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


def _search_results(url: str) -> SearchResults:
    return SearchResults(
        [
            {
                "title": "示例来源",
                "url": url,
                "snippet": "示例摘要",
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

    def test_grounding_warns_when_repair_still_invalid(self) -> None:
        llm = SequenceLLM(
            lambda call_number, messages, tools: _completion(
                "参考 https://evil.example/source"
            )
        )
        result = self._engine(llm).run_turn("请总结这个知识点")

        self.assertEqual(llm.calls, 2)
        self.assertIn("证据校验警告：", result.final_text)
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
