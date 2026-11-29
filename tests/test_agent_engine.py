from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.platforms.real_download import RealDownloadResult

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


class AgentEngineTests(unittest.TestCase):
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
            "content": "这是抓取得到的正文。",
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
