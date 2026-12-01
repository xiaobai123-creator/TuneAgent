from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import AgentTurnResult, EventKind
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.platforms.real_download import RealDownloadResult
from tuneagent.platforms.web_search import SearchResults

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeDownloader:
    def __init__(self) -> None:
        self.downloaded_song_id: int | None = None

    def download(
        self,
        song_id: int,
        dest_dir: str | Path,
        *,
        overwrite: bool = False,
        progress_callback: Any = None,
    ) -> RealDownloadResult:
        del dest_dir, overwrite
        self.downloaded_song_id = song_id
        if progress_callback:
            progress_callback(0, 100)
            progress_callback(100, 100)
        root = Path(tempfile.gettempdir())
        return RealDownloadResult(
            song_id=song_id,
            path=root / f"netease-{song_id}-standard.mp3",
            manifest_path=root / f"netease-{song_id}-standard.mp3.json",
            quality="standard",
            size_bytes=100,
            sha256="test-sha256",
        )

    def check_login(self) -> None:
        return None


class ScriptedLLM:
    def __init__(self) -> None:
        self.calls = 0

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        on_switch: Any = None,
    ) -> LLMCompletion:
        del tools, on_switch
        self.calls += 1
        if self.calls == 1:
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="call-1",
                        name="search_music",
                        arguments_json=json.dumps(
                            {
                                "keyword": "国风",
                                "sort_by": "hot",
                                "limit": 5,
                                "platform": "netease",
                            }
                        ),
                    ),
                ),
                model_name="deepseek",
            )
        self.asserted_tool_result = any(
            message.get("role") == "tool" for message in messages
        )
        return LLMCompletion(
            content="已找到可用国风歌曲。",
            tool_calls=(),
            model_name="deepseek",
        )


class WebChainLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.requested_url = ""
        self.saw_search_result = False
        self.saw_fetched_content = False

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        on_switch: Any = None,
    ) -> LLMCompletion:
        del tools, on_switch
        self.calls += 1
        tool_messages = [
            str(message.get("content", ""))
            for message in messages
            if message.get("role") == "tool"
        ]
        if self.calls == 1:
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="search-1",
                        name="web_search",
                        arguments_json=json.dumps(
                            {"query": "TuneAgent 最新资料"}
                        ),
                    ),
                ),
                model_name="deepseek",
            )
        if self.calls == 2:
            self.saw_search_result = any(
                "https://example.com/current" in content
                for content in tool_messages
            )
            self.requested_url = "https://example.com/current"
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="fetch-1",
                        name="web_fetch",
                        arguments_json=json.dumps(
                            {"url": self.requested_url, "max_chars": 2000}
                        ),
                    ),
                ),
                model_name="deepseek",
            )

        self.saw_fetched_content = any(
            "抓取得到的正文" in content for content in tool_messages
        )
        return LLMCompletion(
            content=(
                "根据网页正文，TuneAgent 已完成搜索与抓取闭环。"
                "来源：https://example.com/current"
            ),
            tool_calls=(),
            model_name="deepseek",
        )


class DuplicateFetchLLM:
    def __init__(self) -> None:
        self.calls = 0

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del messages, tools, on_switch
        self.calls += 1
        if self.calls == 1:
            calls = tuple(
                ToolCall(
                    id=f"fetch-{index}",
                    name="web_fetch",
                    arguments_json=json.dumps(
                        {"url": "https://example.com/blocked"}
                    ),
                )
                for index in range(2)
            )
            return LLMCompletion(
                content="",
                tool_calls=calls,
                model_name="deepseek",
            )
        return LLMCompletion(
            content="页面不可用，已停止重复抓取。",
            tool_calls=(),
            model_name="deepseek",
        )


class EndlessWebSearchLLM:
    def __init__(self) -> None:
        self.calls = 0

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del messages, tools, on_switch
        self.calls += 1
        return LLMCompletion(
            content="",
            tool_calls=(
                ToolCall(
                    id=f"search-{self.calls}",
                    name="web_search",
                    arguments_json=json.dumps(
                        {"query": f"query {self.calls}"}
                    ),
                ),
            ),
            model_name="deepseek",
        )


class ProviderStatusLLM:
    def __init__(self) -> None:
        self.calls = 0

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del messages, tools, on_switch
        self.calls += 1
        if self.calls == 1:
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="search-status",
                        name="web_search",
                        arguments_json=json.dumps({"query": "status"}),
                    ),
                ),
                model_name="deepseek",
            )
        return LLMCompletion(
            content="已获得部分搜索结果。",
            tool_calls=(),
            model_name="deepseek",
        )


class AgentEngineTests(unittest.TestCase):
    def test_turn_result_research_trace_is_backward_compatible(self) -> None:
        result = AgentTurnResult(final_text="ok", events=())
        self.assertEqual(result.research_trace, ())

    def test_empty_input_returns_user_facing_message(self) -> None:
        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        events = []

        result = engine.run_turn("   ", event_sink=events.append)

        self.assertEqual(result.final_text, "请输入搜索或下载请求")
        self.assertTrue(
            any(
                event.kind == EventKind.ASSISTANT_MESSAGE
                and event.message == "请输入搜索或下载请求"
                for event in events
            )
        )

    def test_default_tool_round_limit_is_twelve(self) -> None:
        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        self.assertEqual(engine.max_tool_rounds, 12)
        self.assertEqual(engine.limits.max_web_searches, 6)
        self.assertEqual(engine.limits.max_web_fetches, 6)

    def test_offline_search_emits_structured_results(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(None, tools)
        events = []

        result = engine.run_turn(
            "国风 按热度 前5",
            event_sink=events.append,
        )

        self.assertTrue(any(event.kind == EventKind.OFFLINE_FALLBACK for event in events))
        search_events = [
            event for event in events if event.kind == EventKind.SEARCH_RESULT
        ]
        self.assertEqual(len(search_events), 1)
        self.assertEqual(len(search_events[0].data["songs"]), 5)
        self.assertIn("最终 Top 5", result.final_text)

    def test_offline_web_request_does_not_fall_back_to_music(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(None, tools)
        events = []

        result = engine.run_turn(
            "搜索 Python 最新稳定版的官方发布说明，读取原文并附来源链接",
            event_sink=events.append,
        )

        self.assertIn("web_search/web_fetch", result.final_text)
        self.assertIn("没有产生在线来源", result.final_text)
        self.assertFalse(
            any(event.kind == EventKind.SEARCH_RESULT for event in events)
        )
        self.assertTrue(any(event.kind == EventKind.ERROR for event in events))

    def test_online_engine_executes_tool_call_and_returns_final_text(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        llm = ScriptedLLM()
        engine = AgentEngine(llm, tools)
        events = []

        result = engine.run_turn(
            "搜一下国风最火的5首",
            event_sink=events.append,
        )

        self.assertEqual(result.final_text, "已找到可用国风歌曲。")
        self.assertTrue(llm.asserted_tool_result)
        self.assertTrue(any(event.kind == EventKind.TOOL_STARTED for event in events))
        self.assertTrue(any(event.kind == EventKind.SEARCH_RESULT for event in events))

    def test_web_search_then_fetch_passes_url_and_content_back_to_model(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        llm = WebChainLLM()
        engine = AgentEngine(llm, tools)
        events = []
        search_results = [
            {
                "title": "当前资料",
                "url": "https://example.com/current",
                "snippet": "搜索摘要",
                "published": "",
            }
        ]
        fetched = {
            "ok": True,
            "url": "https://example.com/current",
            "final_url": "https://example.com/current",
            "title": "当前资料正文",
            "content": (
                "这是抓取得到的正文。"
                "该段正文用于验证搜索摘要之外的真实页面内容能够回传模型，"
                "并且长度超过有效正文阈值。为了让有效正文判定稳定，"
                "这里再补充一段足够长的说明文字，确保测试不依赖截断边界，"
                "同时也检查正文会被完整地作为工具结果交给模型。"
            ),
            "truncated": False,
            "content_type": "text/html",
        }

        with (
            patch(
                "tuneagent.agent.tool_executor.search_web_safe",
                return_value=(search_results, ""),
            ),
            patch(
                "tuneagent.agent.tool_executor.fetch_web_safe",
                return_value=(fetched, ""),
            ) as fetch_mock,
        ):
            result = engine.run_turn(
                "搜索 TuneAgent 最新资料并阅读原文",
                event_sink=events.append,
            )

        self.assertTrue(llm.saw_search_result)
        self.assertTrue(llm.saw_fetched_content)
        fetch_mock.assert_called_once_with(
            "https://example.com/current",
            2000,
        )
        self.assertIn("https://example.com/current", result.final_text)
        called_tools = [
            event.data["tool"]
            for event in events
            if event.kind == EventKind.TOOL_STARTED
        ]
        self.assertEqual(called_tools, ["web_search", "web_fetch"])
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and "已读取网页正文" in event.message
                for event in events
            )
        )

    def test_same_failed_fetch_url_is_not_requested_twice(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(DuplicateFetchLLM(), tools)
        with patch(
            "tuneagent.agent.tool_executor.fetch_web_safe",
            return_value=(None, "HTTPError: 403 Forbidden"),
        ) as fetch_mock:
            result = engine.run_turn("读取这个页面")

        self.assertEqual(fetch_mock.call_count, 1)
        self.assertIn("停止重复抓取", result.final_text)

    def test_tool_limit_returns_partial_answer_from_search_results(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(
            EndlessWebSearchLLM(),
            tools,
            max_tool_rounds=3,
        )

        def fake_search(query: str, max_results: int):
            del max_results
            slug = query.replace(" ", "-")
            return (
                SearchResults(
                    [
                        {
                            "title": f"Partial source {slug}",
                            "url": f"https://example.com/{slug}",
                            "snippet": "Useful partial snippet",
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
                        }
                    },
                ),
                "",
            )

        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            side_effect=fake_search,
        ) as search_mock:
            result = engine.run_turn("一直搜索")

        self.assertEqual(search_mock.call_count, 3)
        self.assertIn("已达到本轮工具调用上限", result.final_text)
        self.assertIn("未读取正文", result.final_text)
        self.assertIn("https://example.com/query-3", result.final_text)
        self.assertNotEqual(
            result.final_text,
            "工具调用超过 2 轮，已停止以避免循环",
        )

    def test_cli_status_reports_real_provider_counts(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(ProviderStatusLLM(), tools)
        search_results = SearchResults(
            [
                {
                    "title": "Tavily result",
                    "url": "https://tavily.example/result",
                    "snippet": "",
                    "published": "",
                    "source": "tavily",
                },
                {
                    "title": "Bing result",
                    "url": "https://bing.example/result",
                    "snippet": "",
                    "published": "",
                    "source": "bing",
                },
                {
                    "title": "DeepSeek result",
                    "url": "https://deepseek.example/result",
                    "snippet": "",
                    "published": "",
                    "source": "deepseek",
                },
            ],
            {
                "tavily": {
                    "label": "Tavily",
                    "status": "success",
                    "count": 1,
                    "error": "",
                },
                "bing": {
                    "label": "Bing",
                    "status": "success",
                    "count": 1,
                    "error": "",
                },
                "deepseek": {
                    "label": "DeepSeek",
                    "status": "success",
                    "count": 1,
                    "error": "",
                },
            },
        )
        events = []
        with patch(
            "tuneagent.agent.tool_executor.search_web_safe",
            return_value=(search_results, ""),
        ):
            engine.run_turn("搜索", event_sink=events.append)

        status_messages = [
            event.message
            for event in events
            if event.kind == EventKind.STATUS
        ]
        self.assertTrue(
            any(
                "Tavily 1" in message
                and "DeepSeek 1" in message
                and "Bing 1" in message
                for message in status_messages
            )
        )

    def test_offline_download_requires_confirmation_and_emits_progress(self) -> None:
        downloader = FakeDownloader()
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=lambda: downloader,
        )
        engine = AgentEngine(None, tools)
        events = []

        result = engine.run_turn(
            "下载 12345",
            event_sink=events.append,
            confirm_download=lambda song_id: song_id == 12345,
        )

        self.assertEqual(downloader.downloaded_song_id, 12345)
        self.assertIn("已下载", result.final_text)
        progress_events = [
            event
            for event in events
            if event.kind == EventKind.DOWNLOAD_PROGRESS
        ]
        self.assertGreaterEqual(len(progress_events), 2)
        self.assertTrue(
            any(event.kind == EventKind.DOWNLOAD_RESULT for event in events)
        )


if __name__ == "__main__":
    unittest.main()
