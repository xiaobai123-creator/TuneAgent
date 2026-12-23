from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import (
    LLMClientError,
    LLMCompletion,
    ToolCall,
)
from tuneagent.agent.research import (
    AgentLimits,
    DomainRateLimiter,
    WebResearchState,
    _key_source_reason,
    _url_date_parts,
    _url_out_of_target_period,
    detect_navigation,
)
from tuneagent.agent.session_view import trace_lines
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.harness import HARNESS_AGENT_LIMITS
from tuneagent.platforms.web_search import SearchResults

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VALID_BODY = (
    "这是一段足够长的网页正文，用于验证有效正文计数、证据边界和最终回答。"
    "正文内容只作为测试数据，不包含任何真实凭据或私人信息。"
    "再补充一段文字，确保长度明显超过默认的八十字符阈值。"
)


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
        model_name="fake",
    )


def _search_response(
    urls: list[str],
    *,
    source: str = "tavily",
    sources_by_url: dict[str, list[str]] | None = None,
    authority_tiers: dict[str, str] | None = None,
    titles_by_url: dict[str, str] | None = None,
) -> tuple[SearchResults, str]:
    items = [
        {
            "title": (
                titles_by_url[url]
                if titles_by_url and url in titles_by_url
                else f"来源 {index}"
            ),
            "url": url,
            "snippet": f"摘要 {index}",
            "published": "",
            "source": source,
            "sources": (
                sources_by_url.get(url, [source])
                if sources_by_url
                else [source]
            ),
            **(
                {
                    "authority_tier": authority_tiers[url],
                }
                if authority_tiers and url in authority_tiers
                else {}
            ),
        }
        for index, url in enumerate(urls, start=1)
    ]
    statuses = {
        source: {
            "label": source.title(),
            "status": "success" if items else "empty",
            "count": len(items),
            "error": "",
            "error_type": "",
        }
    }
    return SearchResults(items, statuses), ""


def _fetch_response(
    url: str,
    *,
    content: str = VALID_BODY,
    title: str = "示例正文",
    ok: bool = True,
    error: str = "",
) -> dict[str, Any]:
    if not ok:
        return {"ok": False, "url": url, "error": error}
    return {
        "ok": True,
        "url": url,
        "final_url": url,
        "title": title,
        "content": content,
        "truncated": False,
        "content_type": "text/html",
    }


class FakeDownloader:
    def __init__(self) -> None:
        self.download_calls = 0
        self.downloaded_song_id: int | None = None

    def download(
        self,
        song_id: int,
        dest_dir,
        *,
        overwrite: bool = False,
        progress_callback=None,
    ):
        del dest_dir, overwrite
        self.download_calls += 1
        self.downloaded_song_id = song_id
        if progress_callback:
            progress_callback(100, 100)
        return SimpleNamespace(
            song_id=song_id,
            path=Path("/tmp/fake-download.mp3"),
            size_bytes=1,
            sha256="fake-sha256",
            quality="standard",
        )


class FakeLLM:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls = 0
        self.tools_seen: list[list[dict[str, Any]]] = []
        self.snapshots: list[list[dict[str, Any]]] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="fake")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None):
        del on_switch
        self.calls += 1
        self.tools_seen.append(list(tools))
        self.snapshots.append(
            [
                {
                    "role": message.get("role"),
                    "tool_call_id": message.get("tool_call_id"),
                    "content": str(message.get("content") or ""),
                }
                for message in messages
            ]
        )
        return self.handler(self.calls, messages, tools)


class AdaptiveResearchTests(unittest.TestCase):
    def _run(
        self,
        handler,
        *,
        search_side_effect,
        fetch_side_effect=None,
        limits: AgentLimits | None = None,
        user_text: str = "搜索最新公开资料并读取正文",
        downloader_factory=None,
        confirm_download=None,
    ):
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=downloader_factory,
        )
        llm = FakeLLM(handler)
        engine = AgentEngine(llm, tools, limits=limits)
        events = []
        fetch_side_effect = fetch_side_effect or (
            lambda url, max_chars: (_fetch_response(url), "")
        )
        with (
            patch(
                "tuneagent.agent.tool_executor.search_web_safe",
                side_effect=search_side_effect,
            ) as search_mock,
            patch(
                "tuneagent.agent.tool_executor.fetch_web_safe",
                side_effect=fetch_side_effect,
            ) as fetch_mock,
        ):
            result = engine.run_turn(
                user_text,
                event_sink=events.append,
                confirm_download=confirm_download,
            )
        return result, llm, events, search_mock, fetch_mock

    def test_more_than_two_searches_can_continue_to_fetch(self) -> None:
        def search(query, max_results):
            del max_results
            return _search_response([f"https://example.com/{query.replace(' ', '-')}"])

        def fetch(url, max_chars):
            del max_chars
            return _fetch_response(url), ""

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number <= 3:
                return _completion(
                    _tool_call(
                        f"search-{call_number}",
                        "web_search",
                        {"query": f"query {call_number}"},
                    )
                )
            if call_number == 4:
                return _completion(
                    _tool_call(
                        "fetch-4",
                        "web_fetch",
                        {"url": "https://example.com/query-3"},
                    )
                )
            return _completion(content="已读取正文并给出回答。")

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=search,
            fetch_side_effect=fetch,
        )

        self.assertEqual(search_mock.call_count, 3)
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 5)
        self.assertIn("已读取正文", result.final_text)
        steps = list(result.research_trace)
        self.assertEqual(
            [step["type"] for step in steps],
            ["web_search", "web_search", "web_search", "web_fetch", "stop"],
        )
        self.assertEqual(steps[-1]["stop_reason"], "model_finished")
        self.assertEqual(steps[-1]["valid_content_count"], 1)

    def test_model_can_stop_without_forced_extra_search(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "one query"},
                    )
                )
            return _completion(content="现有证据已足够，直接回答。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/only"]
            ),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(llm.calls, 2)
        self.assertIn("现有证据已足够，直接回答。", result.final_text)
        self.assertIn("https://example.com/only", result.final_text)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )

    def test_parallel_calls_deduplicate_and_write_every_tool_message(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-a",
                        "web_search",
                        {"query": "same query"},
                    ),
                    _tool_call(
                        "search-b",
                        "web_search",
                        {"query": "same query"},
                    ),
                    _tool_call(
                        "fetch-a",
                        "web_fetch",
                        {"url": "https://example.com/only"},
                    ),
                    _tool_call(
                        "fetch-b",
                        "web_fetch",
                        {
                            "url": (
                                "https://example.com/only/"
                                "?utm_source=duplicate-test"
                            )
                        },
                    ),
                )
            return _completion(content="已停止重复调用。")

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/only"]
            ),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(fetch_mock.call_count, 1)
        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertEqual(
            set(tool_messages),
            {"search-a", "search-b", "fetch-a", "fetch-b"},
        )
        self.assertIn('"blocked": "duplicate_query"', tool_messages["search-b"])
        self.assertIn('"blocked": "duplicate_url"', tool_messages["fetch-b"])
        self.assertIn("已停止重复调用", result.final_text)
        blocked_codes = {
            step.get("blocked")
            for step in result.research_trace
            if step.get("blocked")
        }
        self.assertEqual(
            blocked_codes,
            {"duplicate_query", "duplicate_url"},
        )

    def test_research_queue_domain_rate_limit_is_per_host_and_deadline_bound(
        self,
    ) -> None:
        now = [10.0]
        sleeps: list[float] = []

        def clock() -> float:
            return now[0]

        def sleeper(delay: float) -> None:
            sleeps.append(delay)
            now[0] += delay

        limiter = DomainRateLimiter(
            0.25,
            clock=clock,
            sleep=sleeper,
        )
        self.assertEqual(limiter.wait("a.example"), 0.0)
        self.assertEqual(limiter.wait("b.example"), 0.0)
        self.assertEqual(limiter.wait("a.example"), 0.25)
        self.assertEqual(sleeps, [0.25])
        with self.assertRaisesRegex(TimeoutError, "时间上限"):
            limiter.wait(
                "a.example",
                deadline_monotonic=now[0] + 0.1,
            )

    def test_research_queue_requires_discovered_relevant_candidates(
        self,
    ) -> None:
        state = WebResearchState(
            goal="核对 @AlphaRecord 的公开版本",
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        target = "https://target.example/alpha-record"
        mirror = "https://mirror.example/alpha-record"
        unrelated = "https://official.example/old-notice"
        state.observe_search_results(
            [
                {
                    "title": "@AlphaRecord official statement",
                    "snippet": "Public statement for AlphaRecord.",
                    "url": target,
                    "authority_tier": "official",
                },
                {
                    "title": "@AlphaRecord public mirror",
                    "snippet": "Mirror copy of AlphaRecord statement.",
                    "url": mirror,
                },
                {
                    "title": "Unrelated official archive",
                    "snippet": "Historic notices for another entity.",
                    "url": unrelated,
                    "authority_tier": "official",
                },
            ],
            query="AlphaRecord official records",
        )

        self.assertEqual(
            state.fetch_candidate_reason(target)[0],
            "",
        )
        self.assertEqual(
            state.fetch_candidate_reason(mirror)[0],
            "",
        )
        self.assertIn(
            "不相关",
            state.fetch_candidate_reason(unrelated)[0],
        )
        guessed = "https://target.example/guessed-page"
        self.assertIn(
            "未由用户消息",
            state.fetch_candidate_reason(
                guessed,
                allow_undiscovered_single=False,
            )[0],
        )

        state.observe_page_links(
            [
                {
                    "url": "/alpha-record?page=2",
                    "text": "下一页",
                }
            ],
            source_url=target,
        )
        pagination = "https://target.example/alpha-record?page=2"
        self.assertEqual(
            state.fetch_candidate_reason(pagination)[0],
            "",
        )
        self.assertEqual(
            state.page_links[pagination]["navigation_kind"],
            "pagination",
        )

        cached = state.cache_fetch_outcome(
            target,
            outcome="success",
            final_url=target,
            renderer="static",
            content_chars=125,
        )
        hit = state.record_cache_hit(target)
        self.assertEqual(cached["outcome"], "success")
        self.assertTrue(hit["cache_hit"])
        self.assertEqual(state.fetch_cache_hits, 1)

    def test_research_queue_keeps_relevant_title_variants(self) -> None:
        state = WebResearchState(
            goal='找一篇最早报道“大结果”这个说法的原始文章',
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        article = "https://example.com/xin-cange-result"
        unrelated = "https://example.com/unrelated"
        state.observe_search_results(
            [
                {
                    "title": "信参哥，没“结果”",
                    "snippet": "一手采访回顾“拿大结果”说法的传播过程",
                    "url": article,
                },
                {
                    "title": "某地天气结果公告",
                    "snippet": "与本主题无关的普通天气信息",
                    "url": unrelated,
                },
            ],
            query='字母榜 参哥 "拿大结果" 采访',
        )

        self.assertEqual(
            state.fetch_candidate_reason(article)[0],
            "",
        )
        self.assertIn(
            "不相关",
            state.fetch_candidate_reason(unrelated)[0],
        )

    def test_batch_fetches_related_urls_in_parallel_and_isolates_failure(
        self,
    ) -> None:
        first = "https://first.example/report"
        second = "https://second.example/report"
        unrelated = "https://official.example/other-report"
        barrier = threading.Barrier(2)

        def fetch(url, max_chars):
            del max_chars
            barrier.wait(timeout=3)
            if url == second:
                return None, "TimeoutError: timed out"
            return _fetch_response(url), ""

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "AlphaRecord latest report"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-first",
                        "web_fetch",
                        {"url": first},
                    ),
                    _tool_call(
                        "fetch-second",
                        "web_fetch",
                        {"url": second},
                    ),
                    _tool_call(
                        "fetch-unrelated",
                        "web_fetch",
                        {"url": unrelated},
                    ),
                )
            return _completion(
                content=(
                    "已并行尝试相关来源；第一个读取成功，第二个超时。"
                    f"来源：{first}"
                )
            )

        def search(query, max_results):
            del query, max_results
            return _search_response(
                [first, second, unrelated],
                authority_tiers={
                    first: "official",
                    unrelated: "official",
                },
                titles_by_url={
                    first: "@AlphaRecord official report",
                    second: "@AlphaRecord independent report",
                    unrelated: "Unrelated official archive",
                },
            )

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            user_text="查找 @AlphaRecord 的最新报告",
            search_side_effect=search,
            fetch_side_effect=fetch,
            limits=AgentLimits(
                max_web_fetches=2,
                max_parallel_fetches=2,
                fetch_domain_interval_seconds=0,
            ),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual(llm.calls, 3)
        fetch_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        ready_steps = [step for step in fetch_steps if not step.get("blocked")]
        self.assertEqual(len(ready_steps), 2)
        self.assertEqual(
            {step["outcome"] for step in ready_steps},
            {"success", "timeout"},
        )
        self.assertTrue(
            all(
                step["queue_task"]["execution_mode"] == "parallel"
                and step["queue_task"]["batch_size"] == 3
                for step in ready_steps
            )
        )
        blocked = [
            step for step in fetch_steps if step.get("blocked")
        ]
        self.assertEqual(blocked[0]["blocked"], "goal_mismatch")
        self.assertTrue(blocked[0]["queue_blocked"])
        self.assertIn("第一个读取成功，第二个超时", result.final_text)

    def test_batch_fetch_hard_limit_is_enforced(self) -> None:
        first = "https://first.example/page"
        second = "https://second.example/page"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-first",
                        "web_fetch",
                        {"url": first},
                    ),
                    _tool_call(
                        "fetch-second",
                        "web_fetch",
                        {"url": second},
                    ),
                )
            return _completion(content="已达到抓取上限并结束。")

        result, llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            user_text=f"读取 {first} 和 {second}",
            search_side_effect=lambda query, max_results: _search_response([]),
            limits=AgentLimits(
                max_web_fetches=1,
                max_parallel_fetches=2,
                fetch_domain_interval_seconds=0,
            ),
        )

        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 2)
        self.assertEqual(result.research_trace[-1]["fetch_calls"], 1)
        blocked = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch" and step.get("blocked")
        ]
        self.assertEqual(blocked[0]["blocked"], "max_fetches")
        self.assertEqual(result.research_trace[-1]["stop_reason"], "max_fetches")
        self.assertIn("已达到抓取上限", result.final_text)

    def test_fetch_cache_hit_is_recorded_for_duplicate_url(self) -> None:
        first = "https://first.example/page"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-first",
                        "web_fetch",
                        {"url": first},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-first-again",
                        "web_fetch",
                        {
                            "url": (
                                "https://first.example/page"
                                "?utm_source=cache-check"
                            )
                        },
                    )
                )
            return _completion(content="已命中本题缓存。")

        result, llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            user_text=f"读取 {first}",
            search_side_effect=lambda query, max_results: _search_response([]),
            limits=AgentLimits(
                max_web_fetches=3,
                fetch_domain_interval_seconds=0,
            ),
        )

        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(result.research_trace[-1]["fetch_calls"], 1)
        self.assertEqual(result.research_trace[-1]["fetch_cache_hits"], 1)
        blocked = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch" and step.get("blocked")
        ]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["blocked"], "duplicate_url")
        duplicate = blocked[0]
        self.assertTrue(duplicate["cache_hit"])
        self.assertEqual(
            duplicate["cached_outcome"]["outcome"],
            "success",
        )

    def test_semantically_duplicate_parallel_searches_do_not_consume_budget(
        self,
    ) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-a",
                        "web_search",
                        {"query": "Dove's Guide Arundel Castle"},
                    ),
                    _tool_call(
                        "search-b",
                        "web_search",
                        {"query": "Arundel Castle Dove's Guide"},
                    ),
                )
            return _completion(content="已使用第一轮结果。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/guide"]
            ),
            limits=AgentLimits(max_web_searches=2),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(llm.calls, 2)
        self.assertEqual(result.research_trace[-1]["search_calls"], 1)
        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertIn("已有结果", tool_messages["search-b"])
        self.assertIn(
            '"blocked": "duplicate_query"',
            tool_messages["search-b"],
        )

    def test_harness_limits_new_parallel_searches_per_round(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-a",
                        "web_search",
                        {"query": "first distinct query"},
                    ),
                    _tool_call(
                        "search-b",
                        "web_search",
                        {"query": "second distinct query"},
                    ),
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "search-c",
                        "web_search",
                        {"query": "third distinct query"},
                    )
                )
            return _completion(content="已完成两轮搜索。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [f"https://example.com/{query.replace(' ', '-')}"]
            ),
            limits=HARNESS_AGENT_LIMITS,
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(result.research_trace[-1]["search_calls"], 2)
        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertIn("已有结果", tool_messages["search-b"])
        self.assertIn(
            '"blocked": "round_search_limit"',
            tool_messages["search-b"],
        )
        self.assertIn(
            "每轮最多新增 1 个 web_search",
            llm.snapshots[0][0]["content"],
        )

    def test_same_results_twice_stop_after_no_new_evidence(self) -> None:
        def search(query, max_results):
            del query, max_results
            return _search_response(["https://example.com/same"])

        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="没有新增证据，基于已有摘要回答。")
            return _completion(
                _tool_call(
                    f"search-{call_number}",
                    "web_search",
                    {"query": f"query {call_number}"},
                )
            )

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=search,
        )

        self.assertEqual(search_mock.call_count, 3)
        self.assertEqual(llm.calls, 4)
        self.assertEqual(llm.tools_seen[-1], [])
        stop_step = result.research_trace[-1]
        self.assertEqual(stop_step["stop_reason"], "no_new_evidence")
        self.assertEqual(stop_step["no_new_evidence_streak"], 2)
        self.assertIn("证据边界", result.final_text)
        self.assertIn("https://example.com/same", result.final_text)

    def test_two_empty_searches_stop_without_music_fallback(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="没有获得可靠网页结果。")
            return _completion(
                _tool_call(
                    f"search-{call_number}",
                    "web_search",
                    {"query": f"empty {call_number}"},
                )
            )

        result, llm, events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response([]),
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "no_new_evidence",
        )
        last_research = json.loads(
            next(
                message["content"]
                for message in reversed(llm.snapshots[-1])
                if message["role"] == "tool"
            )
        )["research"]
        self.assertEqual(last_research["last_search_outcome"], "no_results")
        self.assertEqual(last_research["search_no_result_count"], 2)
        self.assertEqual(last_research["fetch_failure_count"], 0)
        self.assertIn("没有结果", last_research["guidance"])
        self.assertFalse(
            any(event.kind == EventKind.SEARCH_RESULT for event in events)
        )
        self.assertIn("没有获得可靠网页结果", result.final_text)

    def test_empty_fetch_body_does_not_count_as_valid_content(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "source"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-1",
                        "web_fetch",
                        {"url": "https://example.com/empty"},
                    )
                )
            return _completion(content="页面正文为空，不能作为已核验正文。")

        result, _llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/empty"]
            ),
            fetch_side_effect=lambda url, max_chars: (
                _fetch_response(url, content=""),
                "",
            ),
        )

        self.assertEqual(fetch_mock.call_count, 1)
        fetch_steps = [
            step
            for step in result.research_trace
            if step["type"] == "web_fetch"
        ]
        self.assertEqual(len(fetch_steps), 1)
        self.assertFalse(fetch_steps[0]["valid_content"])
        self.assertEqual(fetch_steps[0]["content_chars"], 0)
        self.assertEqual(fetch_steps[0]["outcome"], "empty")
        self.assertEqual(
            result.research_trace[-1]["valid_content_count"],
            0,
        )

    def test_key_official_source_can_retry_after_two_failures(self) -> None:
        official_url = "https://agency.gov.cn/notices/record"
        fetch_attempts = 0

        def fetch(url, max_chars):
            nonlocal fetch_attempts
            del max_chars
            fetch_attempts += 1
            if fetch_attempts <= 2:
                return None, "TimeoutError: timed out"
            return (
                _fetch_response(
                    url,
                    content=VALID_BODY + " 官方页面正文已成功读取。",
                ),
                "",
            )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "agency official record"},
                    )
                )
            if call_number <= 4:
                return _completion(
                    _tool_call(
                        f"fetch-{call_number}",
                        "web_fetch",
                        {"url": official_url},
                    )
                )
            return _completion(
                content=f"官方记录已读取。来源：{official_url}"
            )

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [official_url],
                authority_tiers={official_url: "official"},
            ),
            fetch_side_effect=fetch,
            limits=HARNESS_AGENT_LIMITS,
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(fetch_mock.call_count, 3)
        self.assertEqual(llm.calls, 5)
        self.assertLessEqual(llm.calls, HARNESS_AGENT_LIMITS.max_tool_rounds)
        fetch_steps = [
            step
            for step in result.research_trace
            if step["type"] == "web_fetch"
        ]
        self.assertEqual(
            [step["outcome"] for step in fetch_steps],
            ["timeout", "timeout", "success"],
        )
        self.assertTrue(fetch_steps[-1]["valid_content"])
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )

    def test_key_source_keeps_reserved_fetch_slot_over_other_pages(self) -> None:
        official_url = "https://agency.gov.cn/notices/key-record"
        other_url = "https://example.com/other"
        unrelated_url = "https://example.com/unrelated"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "key official record"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-other",
                        "web_fetch",
                        {"url": other_url},
                    )
                )
            if call_number == 3:
                return _completion(
                    _tool_call(
                        "fetch-unrelated",
                        "web_fetch",
                        {"url": unrelated_url},
                    )
                )
            if call_number == 4:
                return _completion(
                    _tool_call(
                        "fetch-key",
                        "web_fetch",
                        {"url": official_url},
                    )
                )
            return _completion(
                content=f"已读取关键来源。来源：{official_url}"
            )

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [official_url, other_url],
                authority_tiers={official_url: "official"},
            ),
            limits=AgentLimits(
                max_tool_rounds=6,
                max_web_searches=3,
                max_web_searches_per_round=1,
                max_web_fetches=4,
                reserve_final_model_call=True,
            ),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual(llm.calls, 5)
        executed_urls = [
            call.args[0] for call in fetch_mock.call_args_list
        ]
        self.assertEqual(executed_urls, [other_url, official_url])
        self.assertNotIn(unrelated_url, executed_urls)
        blocked = [
            step
            for step in result.research_trace
            if step.get("blocked") == "reserve_fetch"
        ]
        self.assertEqual(len(blocked), 1)
        self.assertIn(official_url, blocked[0]["message"])

    def test_authority_key_source_requires_goal_anchor_relevance(self) -> None:
        state = WebResearchState(
            goal="查找 Dove's Guide 中 Arundel Castle 的钟楼资料",
            limits=HARNESS_AGENT_LIMITS,
        )
        unrelated = "https://github.com/acme/DOVE"
        target = "https://dove.cccbr.org.uk/tower/10180"

        state.observe_search_results(
            [
                {
                    "title": "DOVE: video super-resolution model",
                    "snippet": "DOVE is a video restoration project.",
                    "url": unrelated,
                    "authority_tier": "trusted",
                },
                {
                    "title": "Dove's Guide for Church Bell Ringers",
                    "snippet": "Arundel Castle tower details and ringing times.",
                    "url": target,
                    "authority_tier": "trusted",
                },
            ],
            query="Dove's Guide Arundel Castle",
        )

        self.assertIn(target, state.key_source_urls)
        self.assertNotIn(unrelated, state.key_source_urls)

    def test_url_date_parts_extracts_path_date_segments(self) -> None:
        self.assertEqual(
            _url_date_parts(
                "https://www2.scut.edu.cn/cs/_t2382/2026/0423/"
                "c45217a625376/page.psp"
            ),
            (2026, 4, 23),
        )
        self.assertEqual(
            _url_date_parts(
                "https://www2.scut.edu.cn/cs/2024/0829/c22291a560486/page.psp"
            ),
            (2024, 8, 29),
        )
        self.assertEqual(
            _url_date_parts(
                "https://www2.scut.edu.cn/cs/2024/0905/c22291a561117/page.htm"
            ),
            (2024, 9, 5),
        )
        self.assertEqual(
            _url_date_parts("https://example.com/cs/2024-08-29/page.htm"),
            (2024, 8, 29),
        )
        self.assertEqual(
            _url_date_parts("https://example.com/cs/2024/08/"),
            (2024, 8, None),
        )
        self.assertIsNone(
            _url_date_parts(
                "https://www2.scut.edu.cn/cs/_t2382/22291/list13.htm"
            )
        )

    def test_url_out_of_target_period_compares_year_only(self) -> None:
        out_of_period = (
            "https://www2.scut.edu.cn/cs/_t2382/2026/0423/"
            "c45217a625376/page.psp"
        )
        in_period = (
            "https://www2.scut.edu.cn/cs/2024/0829/c22291a560486/page.psp"
        )
        undated = "https://www2.scut.edu.cn/cs/_t2382/22291/list13.htm"
        self.assertTrue(_url_out_of_target_period(out_of_period, "2024-08-01"))
        self.assertFalse(_url_out_of_target_period(in_period, "2024-08-01"))
        self.assertFalse(_url_out_of_target_period(out_of_period, ""))
        self.assertFalse(_url_out_of_target_period(undated, "2024-08-01"))

    def test_key_source_reason_rejects_out_of_period_url(self) -> None:
        goal = "统计 2024 年 8 月的本科生通知数量"
        item = {
            "title": "本科生通知",
            "snippet": "计算机科学与工程学院本科生通知",
            "authority_tier": "official",
        }
        in_period = (
            "https://www2.scut.edu.cn/cs/2024/0829/c22291a560486/page.psp"
        )
        out_of_period = (
            "https://www2.scut.edu.cn/cs/_t2382/2026/0423/"
            "c45217a625376/page.psp"
        )
        self.assertEqual(
            _key_source_reason(
                item,
                in_period,
                "本科生通知",
                goal=goal,
                target_date="2024-08-01",
            ),
            "official",
        )
        self.assertEqual(
            _key_source_reason(
                item,
                out_of_period,
                "本科生通知",
                goal=goal,
                target_date="2024-08-01",
            ),
            "",
        )

    def test_out_of_period_key_source_is_excluded_from_reservation(
        self,
    ) -> None:
        state = WebResearchState(
            goal="统计 2024 年 8 月的本科生通知数量",
            limits=HARNESS_AGENT_LIMITS,
        )
        out_of_period = (
            "https://www2.scut.edu.cn/cs/_t2382/2026/0423/"
            "c45217a625376/page.psp"
        )
        in_period = (
            "https://www2.scut.edu.cn/cs/2024/0829/c22291a560486/page.psp"
        )
        state.key_source_urls[out_of_period] = "official"
        state.key_source_urls[in_period] = "official"

        self.assertEqual(state.pending_key_source_urls(), [in_period])
        self.assertNotIn(out_of_period, state.pending_key_source_urls())
        self.assertEqual(state.exhausted_key_source_urls(), [])

    def test_out_of_period_key_source_does_not_reserve_fetch(self) -> None:
        state = WebResearchState(
            goal="统计 2024 年 8 月的本科生通知数量",
            limits=HARNESS_AGENT_LIMITS,
        )
        out_of_period = (
            "https://www2.scut.edu.cn/cs/_t2382/2026/0423/"
            "c45217a625376/page.psp"
        )
        state.key_source_urls[out_of_period] = "official"

        self.assertEqual(
            state.fetch_reservation_reason("https://example.com/other"),
            "",
        )
        self.assertEqual(
            state.search_reservation_reason(
                "本科生通知",
                tool_rounds_remaining=1,
            ),
            "",
        )

    def test_page_path_recognizes_numeric_list_pages(self) -> None:
        for url in (
            "https://www2.scut.edu.cn/cs/p39840c44910/list30.htm",
            "https://www2.scut.edu.cn/cs/p39840c44910/list34.htm",
            "https://example.com/news/index5.html",
            "https://example.com/news3.htm",
            "https://example.com/news/list_30.htm",
        ):
            self.assertEqual(detect_navigation(url), "pagination", url)
        self.assertEqual(
            detect_navigation("https://example.com/notices/page.htm"),
            "",
        )

    def test_navigation_fetch_is_exempt_from_reservation(self) -> None:
        state = WebResearchState(
            goal="统计 2024 年 8 月的本科生通知数量",
            limits=HARNESS_AGENT_LIMITS,
        )
        key_source = "https://example.com/notices/official-record"
        state.key_source_urls[key_source] = "official"
        state.fetch_calls = state.limits.max_web_fetches - 1

        # 分页列表页即使存在未读关键来源，也不被保留拦截
        self.assertEqual(
            state.fetch_reservation_reason(
                "https://www2.scut.edu.cn/cs/p39840c44910/list30.htm"
            ),
            "",
        )
        # 非导航 URL 仍按原逻辑保留
        self.assertTrue(
            state.fetch_reservation_reason("https://example.com/other")
        )

    def test_key_source_relevance_gate_precedes_all_reason_entries(
        self,
    ) -> None:
        goal = "查找 @TargetArchive 的官方报告和相关文件"
        target_document = "https://target.example/reports/TargetArchive"
        target_official = "https://target.example/TargetArchive-notice"
        irrelevant = {
            "authority": "https://authority.example/old-record",
            "document": (
                "https://documents.example/reports/2026-transfer-plan"
            ),
            "official_text": "https://news.example/old-notice",
            "site_match": "https://matched.example/article",
        }
        state = WebResearchState(
            goal=goal,
            limits=HARNESS_AGENT_LIMITS,
        )

        state.observe_search_results(
            [
                {
                    "title": "历史资料",
                    "snippet": "与该目标无关的旧资料",
                    "url": irrelevant["authority"],
                    "authority_tier": "official",
                },
                {
                    "title": "2026 年转专业方案",
                    "snippet": "无关文件",
                    "url": irrelevant["document"],
                },
                {
                    "title": "官方公告",
                    "snippet": "无关旧公告",
                    "url": irrelevant["official_text"],
                },
                {
                    "title": "普通文章",
                    "snippet": "无关内容",
                    "url": irrelevant["site_match"],
                },
                {
                    "title": "TargetArchive 报告",
                    "snippet": "目标存档文件",
                    "url": target_document,
                },
                {
                    "title": "TargetArchive 官方公告",
                    "snippet": "目标相关公告",
                    "url": target_official,
                },
            ],
            query="site:matched.example",
        )

        self.assertEqual(
            state.key_source_urls[target_document],
            "document",
        )
        self.assertEqual(
            state.key_source_urls[target_official],
            "official_text",
        )
        for url in irrelevant.values():
            with self.subTest(url=url):
                self.assertNotIn(url, state.key_source_urls)

    def test_harness_reservation_invariant_ignores_irrelevant_sources(
        self,
    ) -> None:
        goal = "查找 @TargetArchive 的官方报告"
        target = "https://target.example/reports/TargetArchive"
        irrelevant_urls = [
            "https://authority.example/old-record",
            "https://documents.example/reports/2026-transfer-plan",
            "https://news.example/old-notice",
            "https://matched.example/article",
        ]
        state = WebResearchState(
            goal=goal,
            limits=HARNESS_AGENT_LIMITS,
        )

        state.observe_search_results(
            [
                {
                    "title": "历史资料",
                    "snippet": "无关资料",
                    "url": irrelevant_urls[0],
                    "authority_tier": "trusted",
                },
                {
                    "title": "2026 年转专业方案",
                    "snippet": "无关文件",
                    "url": irrelevant_urls[1],
                },
                {
                    "title": "官方公告",
                    "snippet": "无关公告",
                    "url": irrelevant_urls[2],
                },
                {
                    "title": "普通文章",
                    "snippet": "无关内容",
                    "url": irrelevant_urls[3],
                },
            ],
            query="site:matched.example",
        )

        self.assertEqual(state.key_source_urls, {})
        self.assertEqual(state.fetch_reservation_reason(target), "")
        self.assertEqual(
            state.search_reservation_reason(
                "TargetArchive 查询",
                tool_rounds_remaining=1,
            ),
            "",
        )

        state.observe_search_results(
            [
                {
                    "title": "TargetArchive 报告",
                    "snippet": "目标存档文件",
                    "url": target,
                }
            ],
            query="TargetArchive report",
        )
        self.assertEqual(set(state.key_source_urls), {target})

        state.fetch_calls = HARNESS_AGENT_LIMITS.max_web_fetches - 1
        self.assertEqual(state.fetch_reservation_reason(target), "")
        fetch_reservation = state.fetch_reservation_reason(
            "https://ordinary.example/page"
        )
        search_reservation = state.search_reservation_reason(
            "new query",
            tool_rounds_remaining=1,
        )
        self.assertIn(target, fetch_reservation)
        self.assertIn(target, search_reservation)
        for url in (*irrelevant_urls, "https://ordinary.example/page"):
            self.assertNotIn(url, fetch_reservation)
        for url in irrelevant_urls:
            self.assertNotIn(url, search_reservation)

    def test_goal_handle_relevance_does_not_reserve_fetch_for_unrelated_site(
        self,
    ) -> None:
        target = "https://www.youtube.com/@NGCTaiwan/videos"
        unrelated = "https://trusted.example/old-news"
        state = WebResearchState(
            goal="查看 @NGCTaiwan 的最新视频",
            limits=AgentLimits(max_web_fetches=1),
        )

        state.observe_search_results(
            [
                {
                    "title": "Old historical article",
                    "snippet": "Unrelated historical news.",
                    "url": unrelated,
                    "authority_tier": "official",
                },
                {
                    "title": "NGCTaiwan - YouTube",
                    "snippet": "Channel videos and playlists.",
                    "url": target,
                    "authority_tier": "trusted",
                },
            ],
            query="NGCTaiwan videos",
        )

        self.assertIn(target, state.key_source_urls)
        self.assertNotIn(unrelated, state.key_source_urls)
        self.assertEqual(state.fetch_reservation_reason(target), "")
        self.assertIn(
            target,
            state.fetch_reservation_reason(
                "https://example.com/unrelated-page"
            ),
        )

    def test_exhausted_key_source_releases_reservation_for_goal_anchor(
        self,
    ) -> None:
        first_key = "https://one.example/dove-guide"
        second_key = "https://two.example/arundel-castle"
        target = "https://dove.cccbr.org.uk/tower/10180"
        state = WebResearchState(
            goal="查找 Dove's Guide 中 Arundel Castle 的钟楼资料",
            limits=AgentLimits(
                max_web_fetches=6,
                max_key_source_fetch_attempts=3,
            ),
        )
        state.observe_search_results(
            [
                {
                    "title": "Dove's Guide",
                    "snippet": "Church bell ringing directory.",
                    "url": first_key,
                    "authority_tier": "official",
                },
                {
                    "title": "Arundel Castle",
                    "snippet": "Tower and visiting information.",
                    "url": second_key,
                    "authority_tier": "official",
                },
            ],
            query="Dove's Guide Arundel Castle",
        )
        for _ in range(3):
            state.register_fetch(first_key)

        self.assertIn(
            second_key,
            state.fetch_reservation_reason("https://example.com/other"),
        )
        self.assertEqual(state.fetch_reservation_reason(target), "")

    def test_reserved_fetch_round_still_stays_within_harness_model_cap(
        self,
    ) -> None:
        official_url = "https://agency.gov.cn/notices/reserved"

        def search(query, max_results):
            del max_results
            return _search_response(
                [official_url, f"https://example.com/{query}"],
                authority_tiers={official_url: "official"},
            )

        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="使用已读关键来源回答。")
            if call_number <= 5:
                if call_number == 5:
                    return _completion(
                        _tool_call(
                            "fetch-key",
                            "web_fetch",
                            {"url": official_url},
                        )
                    )
                return _completion(
                    _tool_call(
                        f"search-{call_number}",
                        "web_search",
                        {"query": f"q{call_number}"},
                    )
                )
            return _completion(content="不应创建额外模型调用。")

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=search,
            limits=AgentLimits(
                max_tool_rounds=6,
                max_web_searches=3,
                max_web_searches_per_round=1,
                max_web_fetches=4,
                reserve_final_model_call=True,
            ),
        )

        self.assertEqual(search_mock.call_count, 3)
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 6)
        self.assertEqual(llm.tools_seen[-1], [])
        self.assertTrue(
            any(
                step.get("blocked") == "reserve_fetch"
                for step in result.research_trace
            )
        )
        self.assertIn("使用已读关键来源回答", result.final_text)

    def test_page_without_target_date_can_move_to_archive_page(self) -> None:
        current_url = "https://agency.gov.cn/notices/current"
        archive_url = "https://agency.gov.cn/archive/2021/05"
        archive_body = VALID_BODY + " 该归档页记录 2021年5月 的公告。"

        def fetch(url, max_chars):
            del max_chars
            return _fetch_response(
                url,
                content=archive_body if url == archive_url else VALID_BODY,
            ), ""

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-current",
                        "web_search",
                        {"query": "agency official notices"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-current",
                        "web_fetch",
                        {"url": current_url},
                    )
                )
            if call_number == 3:
                return _completion(
                    _tool_call(
                        "search-archive",
                        "web_search",
                        {
                            "query": (
                                "site:agency.gov.cn 2021年5月 归档"
                            )
                        },
                    )
                )
            if call_number == 4:
                return _completion(
                    _tool_call(
                        "fetch-archive",
                        "web_fetch",
                        {"url": archive_url},
                    )
                )
            return _completion(
                content=(
                    "2021年5月公告已从归档页核实。"
                    f"来源：{archive_url}"
                )
            )

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [current_url],
                authority_tiers={current_url: "official"},
            ),
            fetch_side_effect=fetch,
            limits=HARNESS_AGENT_LIMITS,
            user_text="请核实 2021年5月 的官方公告",
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual(llm.calls, 5)
        self.assertIn(
            '"target_date_present": false',
            "\n".join(
                message["content"]
                for message in llm.snapshots[2]
                if message["role"] == "tool"
            ),
        )
        fetch_steps = [
            step
            for step in result.research_trace
            if step["type"] == "web_fetch"
        ]
        self.assertFalse(fetch_steps[0]["target_date_present"])
        self.assertTrue(fetch_steps[1]["target_date_present"])
        archive_search = next(
            step
            for step in result.research_trace
            if step["type"] == "web_search"
            and step.get("navigation_kind")
        )
        self.assertEqual(archive_search["new_unique_urls"], 0)
        self.assertEqual(archive_search["navigation_kind"], "archive")
        self.assertEqual(archive_search["no_new_evidence_streak"], 0)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )

    def test_pagination_searches_do_not_increment_no_new_evidence(self) -> None:
        repeated_url = "https://example.com/listing"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number <= 3:
                return _completion(
                    _tool_call(
                        f"search-{call_number}",
                        "web_search",
                        {"query": f"公告 第{call_number}页"},
                    )
                )
            return _completion(content="已完成分页检索。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [repeated_url]
            ),
        )

        self.assertEqual(search_mock.call_count, 3)
        self.assertEqual(llm.calls, 4)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )
        pagination_steps = [
            step
            for step in result.research_trace
            if step.get("navigation_kind") == "pagination"
        ]
        self.assertEqual(len(pagination_steps), 3)
        self.assertTrue(
            all(
                step["no_new_evidence_streak"] == 0
                for step in pagination_steps
            )
        )

    def test_navigation_fetches_do_not_increment_no_new_evidence(self) -> None:
        page_two = "https://example.com/list/page/2"
        page_three = "https://example.com/list/page/3"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-page-2",
                        "web_fetch",
                        {"url": page_two},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-page-3",
                        "web_fetch",
                        {"url": page_three},
                    )
                )
            return _completion(content="分页页面没有新增正文。")

        result, llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                []
            ),
            fetch_side_effect=lambda url, max_chars: (
                _fetch_response(url, content=""),
                "",
            ),
        )

        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )
        fetch_steps = [
            step
            for step in result.research_trace
            if step["type"] == "web_fetch"
        ]
        self.assertEqual(
            [step["navigation_kind"] for step in fetch_steps],
            ["pagination", "pagination"],
        )
        self.assertTrue(
            all(step["no_new_evidence_streak"] == 0 for step in fetch_steps)
        )

    def test_date_navigation_search_does_not_increment_no_new_evidence(
        self,
    ) -> None:
        repeated_url = "https://example.com/notices"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-current",
                        "web_search",
                        {"query": "公开公告"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "search-date",
                        "web_search",
                        {"query": "site:example.com 2021年5月"},
                    )
                )
            return _completion(content="日期导航没有新增来源。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [repeated_url]
            ),
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )
        date_step = next(
            step
            for step in result.research_trace
            if step["type"] == "web_search"
            and step.get("navigation_kind") == "date"
        )
        self.assertEqual(date_step["new_unique_urls"], 0)
        self.assertEqual(date_step["no_new_evidence_streak"], 0)

    def test_sources_found_but_fetch_failed_is_not_search_no_result(
        self,
    ) -> None:
        source_url = "https://example.com/source"
        blocked_url = "https://example.com/second"

        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="已找到来源，但正文抓取失败。")
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "public source"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-1",
                        "web_fetch",
                        {"url": source_url},
                    )
                )
            return _completion(
                _tool_call(
                    "fetch-2",
                    "web_fetch",
                    {"url": blocked_url},
                )
            )

        result, llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [source_url]
            ),
            fetch_side_effect=lambda url, max_chars: (
                None,
                "HTTPError: 503 Service Unavailable",
            ),
            limits=AgentLimits(max_web_fetches=1),
        )

        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 4)
        tool_messages = [
            message["content"]
            for message in llm.snapshots[2]
            if message["role"] == "tool"
        ]
        research = json.loads(tool_messages[-1])["research"]
        self.assertEqual(research["last_search_outcome"], "results")
        self.assertEqual(research["last_fetch_outcome"], "error")
        self.assertEqual(research["search_no_result_count"], 0)
        self.assertEqual(research["fetch_failure_count"], 1)
        self.assertIn("不是搜索无结果", research["guidance"])
        self.assertIn(
            "已找到候选来源，但正文抓取失败或为空，这不是搜索无结果",
            result.final_text,
        )

    def test_search_hard_limit_calls_model_once_then_answers(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="达到上限后的有限回答。")
            return _completion(
                _tool_call(
                    f"search-{call_number}",
                    "web_search",
                    {"query": f"unique {call_number}"},
                )
            )

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [f"https://example.com/{query.replace(' ', '-')}"]
            ),
            limits=AgentLimits(max_web_searches=2),
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(llm.calls, 4)
        self.assertEqual(llm.tools_seen[-1], [])
        stop_step = result.research_trace[-1]
        self.assertEqual(stop_step["stop_reason"], "max_searches")
        self.assertIn("达到上限后的有限回答", result.final_text)
        self.assertIn("证据边界", result.final_text)
        self.assertIn("https://example.com/unique-2", result.final_text)

    def test_fetch_hard_limit_is_enforced(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="抓取达到上限。")
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "source"},
                    )
                )
            return _completion(
                _tool_call(
                    f"fetch-{call_number}",
                    "web_fetch",
                    {"url": f"https://example.com/fetch-{call_number}"},
                )
            )

        result, llm, _events, _search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/fetch-2"]
            ),
            limits=AgentLimits(max_web_fetches=1),
        )

        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.tools_seen[-1], [])
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "max_fetches",
        )

    def test_time_limit_finalizes_once_without_tools(self) -> None:
        def handler(call_number, messages, tools):
            del call_number, messages, tools
            return _completion(content="时间上限后的有限回答。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response([]),
            limits=AgentLimits(max_turn_seconds=0),
        )

        self.assertEqual(search_mock.call_count, 0)
        self.assertEqual(llm.calls, 1)
        self.assertEqual(llm.tools_seen[0], [])
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "time_limit",
        )
        self.assertIn("时间上限后的有限回答", result.final_text)

    def test_finalization_tool_calls_are_not_executed(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(
                    _tool_call(
                        "late-search",
                        "web_search",
                        {"query": "must not run"},
                    )
                )
            return _completion(
                _tool_call(
                    f"search-{call_number}",
                    "web_search",
                    {"query": f"query {call_number}"},
                )
            )

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [f"https://example.com/{query.replace(' ', '-')}"]
            ),
            limits=AgentLimits(max_web_searches=1),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(llm.calls, 3)
        self.assertEqual(llm.tools_seen[-1], [])
        self.assertIn("有限回答", result.final_text)
        self.assertIn("https://example.com/query-1", result.final_text)

    def test_model_failure_after_research_uses_structured_fallback(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "source"},
                    )
                )
            raise LLMClientError("model down")

        result, llm, events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/source"]
            ),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(llm.calls, 2)
        self.assertIn("以下仅为搜索摘要", result.final_text)
        self.assertIn("https://example.com/source", result.final_text)
        self.assertFalse(
            any(event.kind == EventKind.SEARCH_RESULT for event in events)
        )
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_unavailable",
        )

    def test_ambiguous_query_can_issue_complementary_searches(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-a",
                        "web_search",
                        {"query": "滑动变祖器 网页版 链接"},
                    ),
                    _tool_call(
                        "search-b",
                        "web_search",
                        {"query": "滑动变祖器 同音字 别名"},
                    ),
                    content=(
                        "task_type=ambiguous_link；候选理解：可能是谐音或别名；"
                        "wanted_artifact=网页版链接"
                    ),
                )
            return _completion(content="目前能核实的信息有限。")

        result, llm, _events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [f"https://example.com/{query.replace(' ', '-')}"]
            ),
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(llm.calls, 2)
        rendered = "\n".join(trace_lines(result.research_trace))
        self.assertIn("滑动变祖器 网页版 链接", rendered)
        self.assertIn("滑动变祖器 同音字 别名", rendered)
        self.assertNotIn("候选理解", rendered)
        self.assertIn("目前能核实的信息有限", result.final_text)

    def test_trace_omits_body_secrets_and_hidden_content(self) -> None:
        secret = "sk-test-must-not-appear"
        body = VALID_BODY + secret

        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "trace"},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "fetch-1",
                        "web_fetch",
                        {"url": "https://example.com/trace"},
                    )
                )
            return _completion(content="回答。")

        result, _llm, _events, _search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/trace"]
            ),
            fetch_side_effect=lambda url, max_chars: (
                _fetch_response(url, content=body),
                "",
            ),
        )

        serialized = json.dumps(
            result.research_trace,
            ensure_ascii=False,
        )
        self.assertNotIn(secret, serialized)
        self.assertNotIn(VALID_BODY, serialized)
        self.assertNotIn("Authorization", serialized)
        fetch_steps = [
            step
            for step in result.research_trace
            if step["type"] == "web_fetch"
        ]
        self.assertEqual(fetch_steps[0]["content_chars"], len(body.strip()))
        self.assertTrue(fetch_steps[0]["valid_content"])

    def test_search_limit_in_same_batch_still_allows_fetch_and_answer(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "search-1",
                        "web_search",
                        {"query": "q1"},
                    ),
                    _tool_call(
                        "search-2",
                        "web_search",
                        {"query": "q2"},
                    ),
                    _tool_call(
                        "search-3",
                        "web_search",
                        {"query": "q3"},
                    ),
                    _tool_call(
                        "fetch-1",
                        "web_fetch",
                        {"url": "https://example.com/q1"},
                    ),
                )
            if not tools:
                return _completion(content="有限回答。")
            return _completion(
                content=(
                    "已读取正文并给出回答。"
                    "来源：https://example.com/q1"
                )
            )

        result, llm, _events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                [f"https://example.com/{query}"]
            ),
            limits=AgentLimits(max_web_searches=2),
            user_text="请搜索资料并读取 https://example.com/q1 的正文",
        )

        self.assertEqual(search_mock.call_count, 2)
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertEqual(llm.calls, 2)
        self.assertIn("已读取正文", result.final_text)
        fetch_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        self.assertEqual(len(fetch_steps), 1)
        self.assertEqual(fetch_steps[0]["outcome"], "success")
        blocked_steps = [
            step
            for step in result.research_trace
            if step.get("blocked") == "max_searches"
        ]
        self.assertEqual(len(blocked_steps), 1)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )

    def test_budget_guidance_prioritizes_fetch_and_marks_search_limit(self) -> None:
        state = WebResearchState(
            goal="查找公开资料",
            limits=AgentLimits(max_web_searches=1),
        )
        state.observe_search_results(
            [
                {
                    "title": "资料页",
                    "url": "https://example.com/source",
                    "snippet": "资料摘要",
                }
            ]
        )
        state.register_search("q1")
        guidance = state.budget_context()["guidance"]
        self.assertIn("不要连续多次只搜索不抓取", guidance)
        state.register_search("q2")
        guidance = state.budget_context()["guidance"]
        self.assertIn("不能再新增 web_search", guidance)

    def test_web_stop_does_not_block_music_search_in_same_completion(self) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="最终回答。")
            if call_number > 1:
                return _completion(
                    content=(
                        "已读取候选正文并回答。"
                        "来源：https://example.com/q1"
                    )
                )
            return _completion(
                _tool_call(
                    "search-a",
                    "web_search",
                    {"query": "q1"},
                ),
                _tool_call(
                    "search-b",
                    "web_search",
                    {"query": "q2"},
                ),
                _tool_call(
                    "fetch-c",
                    "web_fetch",
                    {"url": "https://example.com/q1"},
                ),
                _tool_call(
                    "music-d",
                    "search_music",
                    {
                        "keyword": "国风",
                        "sort_by": "hot",
                        "limit": 3,
                    },
                ),
            )

        result, llm, events, search_mock, fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/q1"]
            ),
            limits=AgentLimits(max_web_searches=1),
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertTrue(
            any(event.kind == EventKind.SEARCH_RESULT for event in events)
        )

        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertIn('"blocked": "max_searches"', tool_messages["search-b"])
        self.assertIn('"ok": true', tool_messages["fetch-c"])
        self.assertIn('"ok": true', tool_messages["music-d"])

        blocked_steps = [
            step
            for step in result.research_trace
            if step.get("blocked") == "max_searches"
        ]
        self.assertEqual(len(blocked_steps), 1)
        self.assertIn("已读取候选正文", result.final_text)
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "model_finished",
        )

    def test_web_stop_does_not_bypass_cancelled_download_confirmation(self) -> None:
        downloader = FakeDownloader()
        confirm_calls: list[int] = []

        def handler(call_number, messages, tools):
            del call_number, messages
            if not tools:
                return _completion(content="最终回答。")
            return _completion(
                _tool_call(
                    "search-a",
                    "web_search",
                    {"query": "q1"},
                ),
                _tool_call(
                    "search-b",
                    "web_search",
                    {"query": "q2"},
                ),
                _tool_call(
                    "download-d",
                    "download_song",
                    {"song_id": 12345},
                ),
            )

        def confirm_download(song_id: int) -> bool:
            confirm_calls.append(song_id)
            return False

        result, llm, events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/q1"]
            ),
            limits=AgentLimits(max_web_searches=1),
            downloader_factory=lambda: downloader,
            confirm_download=confirm_download,
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(confirm_calls, [12345])
        self.assertEqual(downloader.download_calls, 0)
        self.assertTrue(
            any(
                event.kind == EventKind.STATUS
                and "已取消下载" in event.message
                for event in events
            )
        )
        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertIn('"cancelled": true', tool_messages["download-d"])
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "max_searches",
        )

    def test_web_stop_still_runs_confirmed_download(self) -> None:
        downloader = FakeDownloader()
        confirm_calls: list[int] = []

        def handler(call_number, messages, tools):
            del call_number, messages
            if not tools:
                return _completion(content="最终回答。")
            return _completion(
                _tool_call(
                    "search-a",
                    "web_search",
                    {"query": "q1"},
                ),
                _tool_call(
                    "search-b",
                    "web_search",
                    {"query": "q2"},
                ),
                _tool_call(
                    "download-d",
                    "download_song",
                    {"song_id": 67890},
                ),
            )

        def confirm_download(song_id: int) -> bool:
            confirm_calls.append(song_id)
            return True

        result, llm, events, search_mock, _fetch_mock = self._run(
            handler,
            search_side_effect=lambda query, max_results: _search_response(
                ["https://example.com/q1"]
            ),
            limits=AgentLimits(max_web_searches=1),
            downloader_factory=lambda: downloader,
            confirm_download=confirm_download,
        )

        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(confirm_calls, [67890])
        self.assertEqual(downloader.download_calls, 1)
        self.assertEqual(downloader.downloaded_song_id, 67890)
        self.assertTrue(
            any(
                event.kind == EventKind.DOWNLOAD_RESULT
                for event in events
            )
        )
        tool_messages = {
            message["tool_call_id"]: message["content"]
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        }
        self.assertIn('"ok": true', tool_messages["download-d"])
        self.assertIn("fake-download.mp3", tool_messages["download-d"])
        self.assertEqual(
            result.research_trace[-1]["stop_reason"],
            "max_searches",
        )


if __name__ == "__main__":
    unittest.main()
