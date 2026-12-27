from __future__ import annotations

import io
import json
import os
import time
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_web_fetch import FakeResponse
from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import AgentTurnResult
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMCompletion,
    ModelConfig,
)
from tuneagent.agent.research import AgentLimits, WebResearchState
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.platforms import web_fetch
from tuneagent.harness import (
    HARNESS_AGENT_LIMITS,
    HARNESS_INTERNAL_HARD_TIMEOUT_SECONDS,
    HARNESS_PLATFORM_HARD_TIMEOUT_SECONDS,
    HARNESS_SAFETY_MARGIN_SECONDS,
    run_harness_prompt,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _html(
    body: str,
    title: str = "Title",
    *,
    final_url: str = "https://example.com/article",
) -> FakeResponse:
    payload = (
        f"<html><head><title>{title}</title></head><body>{body}</body></html>"
    ).encode("utf-8")
    return FakeResponse(
        payload,
        "text/html; charset=utf-8",
        final_url=final_url,
    )


class FetchResilienceTests(unittest.TestCase):
    def test_transient_timeout_retries_once_within_deadline_context(self) -> None:
        attempts: list[dict[str, object]] = []
        calls = {"count": 0}

        def open_url(url: str, **_kwargs: object) -> FakeResponse:
            del url
            calls["count"] += 1
            if calls["count"] == 1:
                raise TimeoutError("timed out")
            return _html("<p>" + "可读正文" * 30 + "</p>")

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch("tuneagent.platforms.web_fetch._open_url", open_url),
            web_fetch.fetch_deadline_context(
                time.monotonic() + 10,
                max_fetch_seconds=5,
                attempt_log=attempts,
            ),
        ):
            result, error = web_fetch.fetch_web_safe("https://example.com/a")

        self.assertEqual(error, "")
        assert result is not None
        self.assertIn("可读正文", result["content"])
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(attempts), 2)  # 1 failure + 1 success
        self.assertEqual(attempts[0]["failure_kind"], "timeout")
        self.assertEqual(attempts[1]["outcome"], "success")

    def test_non_retryable_http_error_is_not_retried(self) -> None:
        attempts: list[dict[str, object]] = []
        calls = {"count": 0}

        def open_url(url: str, **_kwargs: object) -> FakeResponse:
            del url
            calls["count"] += 1
            raise web_fetch.urllib.error.HTTPError(
                "https://example.com/missing",
                404,
                "Not Found",
                Message(),
                io.BytesIO(),
            )

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch("tuneagent.platforms.web_fetch._open_url", open_url),
            web_fetch.fetch_deadline_context(
                time.monotonic() + 10,
                max_fetch_seconds=5,
                attempt_log=attempts,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/missing"
            )

        self.assertIsNone(result)
        self.assertIn("404", error)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(attempts[0]["failure_kind"], "http_4xx")

    def test_no_retry_when_deadline_too_close(self) -> None:
        calls = {"count": 0}

        def open_url(url: str, **_kwargs: object) -> FakeResponse:
            del url
            calls["count"] += 1
            raise TimeoutError("timed out")

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch("tuneagent.platforms.web_fetch._open_url", open_url),
            web_fetch.fetch_deadline_context(time.monotonic() + 0.4),
        ):
            result, error = web_fetch.fetch_web_safe("https://example.com/a")

        self.assertIsNone(result)
        self.assertIn("timed out", error)
        self.assertEqual(calls["count"], 1)

    def test_fetch_deadline_context_caps_single_url_stage_timeout(self) -> None:
        with web_fetch.fetch_deadline_context(
            time.monotonic() + 100,
            max_fetch_seconds=0.5,
        ):
            self.assertLessEqual(web_fetch._effective_timeout(10.0), 0.6)

    def test_error_template_triggers_archive_fallback(self) -> None:
        opened: list[str] = []
        attempts: list[dict[str, object]] = []

        def open_url(url: str, **_kwargs: object) -> FakeResponse:
            opened.append(url)
            if "wayback/available" in url:
                payload = {
                    "archived_snapshots": {
                        "closest": {
                            "available": True,
                            "url": (
                                "https://web.archive.org/web/2017/"
                                "https://example.com/old"
                            ),
                        }
                    }
                }
                return FakeResponse(
                    json.dumps(payload).encode("utf-8"),
                    "application/json",
                )
            if "web.archive.org" in url:
                return _html(
                    "<article><h1>Archived notice</h1><p>"
                    + "存档正文内容" * 30
                    + "</p></article>",
                    title="Archived notice",
                    final_url=url,
                )
            return _html(
                "提示：无效的文章参数！首页 关闭此页",
                title="提示信息",
            )

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch("tuneagent.platforms.web_fetch._open_url", open_url),
            web_fetch.fetch_deadline_context(
                time.monotonic() + 20,
                max_fetch_seconds=15,
                attempt_log=attempts,
            ),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/old-article"
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertIn("存档正文内容", result["content"])
        metadata = result["metadata"]
        self.assertEqual(metadata["archive_fallback"], "success")
        self.assertEqual(
            metadata["archive_original_url"],
            "https://example.com/old-article",
        )
        self.assertEqual(
            metadata["evidence_source"]["tier"],
            5,
        )
        self.assertTrue(any("wayback/available" in item for item in opened))
        self.assertTrue(any(item.get("stage") == "archive" for item in attempts))

    def test_error_template_skips_archive_when_time_is_low(self) -> None:
        opened: list[str] = []

        def open_url(url: str, **_kwargs: object) -> FakeResponse:
            opened.append(url)
            return _html(
                "提示：无效的文章参数！首页 关闭此页",
                title="提示信息",
            )

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.firecrawl_fallback_enabled",
                return_value=False,
            ),
            patch("tuneagent.platforms.web_fetch._open_url", open_url),
            web_fetch.fetch_deadline_context(time.monotonic() + 1.0),
        ):
            result, error = web_fetch.fetch_web_safe(
                "https://example.com/old-article"
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertIn("无效的文章参数", result["content"])
        self.assertEqual(len(opened), 1)


class HostCircuitTests(unittest.TestCase):
    def test_host_circuit_opens_after_consecutive_transient_failures(self) -> None:
        state = WebResearchState(
            limits=AgentLimits(
                host_failure_threshold=2,
                host_circuit_cooldown_seconds=60,
            )
        )
        url = "https://example.com/a"
        state.observe_host_fetch_result(
            url, ok=False, failure_kind="timeout"
        )
        self.assertEqual(state.host_circuit_reason(url), "")
        state.observe_host_fetch_result(
            url, ok=False, failure_kind="timeout"
        )
        self.assertIn("抓取熔断", state.host_circuit_reason(url))

        # Non-transient failures do not trip the circuit.
        other = WebResearchState(
            limits=AgentLimits(host_failure_threshold=2)
        )
        other.observe_host_fetch_result(
            "https://other.example/a", ok=False, failure_kind="access_boundary"
        )
        other.observe_host_fetch_result(
            "https://other.example/b", ok=False, failure_kind="http_4xx"
        )
        self.assertEqual(
            other.host_circuit_reason("https://other.example/c"), ""
        )

    def test_success_resets_host_failure_state(self) -> None:
        state = WebResearchState(
            limits=AgentLimits(host_failure_threshold=2)
        )
        url = "https://example.com/a"
        state.observe_host_fetch_result(url, ok=False, failure_kind="timeout")
        state.observe_host_fetch_result(url, ok=True)
        state.observe_host_fetch_result(url, ok=False, failure_kind="timeout")
        self.assertEqual(state.host_circuit_reason(url), "")

    def test_blocked_web_call_reports_host_circuit_without_consuming_budget(
        self,
    ) -> None:
        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        state = WebResearchState(
            limits=AgentLimits(host_failure_threshold=2)
        )
        url = "https://example.com/a"
        state.observe_host_fetch_result(url, ok=False, failure_kind="timeout")
        state.observe_host_fetch_result(url, ok=False, failure_kind="timeout")
        reason, code, _details = engine._blocked_web_call(
            "web_fetch", {"url": url}, state
        )
        self.assertIn("抓取熔断", reason)
        self.assertEqual(code, "host_circuit_open")
        self.assertEqual(state.fetch_calls, 0)


class DeadlineBudgetTests(unittest.TestCase):
    def test_harness_limits_leave_finalization_reserve(self) -> None:
        self.assertEqual(HARNESS_PLATFORM_HARD_TIMEOUT_SECONDS, 180.0)
        self.assertGreaterEqual(HARNESS_SAFETY_MARGIN_SECONDS, 10.0)
        self.assertEqual(
            HARNESS_INTERNAL_HARD_TIMEOUT_SECONDS,
            HARNESS_PLATFORM_HARD_TIMEOUT_SECONDS
            - HARNESS_SAFETY_MARGIN_SECONDS,
        )
        self.assertLessEqual(
            HARNESS_AGENT_LIMITS.max_turn_seconds,
            HARNESS_INTERNAL_HARD_TIMEOUT_SECONDS
            - HARNESS_AGENT_LIMITS.final_reserve_seconds,
        )
        self.assertIsNotNone(HARNESS_AGENT_LIMITS.max_fetch_seconds)

    def test_research_deadline_is_capped_by_hard_deadline_minus_reserve(self) -> None:
        now = time.monotonic()
        state = WebResearchState(
            limits=AgentLimits(
                max_turn_seconds=100,
                final_reserve_seconds=40,
            ),
            started_at=now,
            hard_deadline_monotonic=now + 60,
        )
        self.assertAlmostEqual(
            state.deadline_monotonic,
            now + 20,
            delta=0.2,
        )
        self.assertGreaterEqual(state.hard_remaining_seconds() or 0, 59)

    def test_finalization_skips_model_when_hard_deadline_too_close(self) -> None:
        calls = {"count": 0}

        class CountingLLM:
            @property
            def current_model(self):
                return SimpleNamespace(name="fake")

            def has_any_api_key(self) -> bool:
                return True

            def complete(self, messages, tools, *, on_switch=None):
                del messages, tools, on_switch
                calls["count"] += 1
                return LLMCompletion(
                    content="不应调用",
                    tool_calls=(),
                    model_name="fake",
                )

        limits = AgentLimits(
            max_turn_seconds=0,
            final_reserve_seconds=40,
            min_finalization_seconds=8,
            min_grounding_seconds=18,
        )
        engine = AgentEngine(
            CountingLLM(),
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=limits,
        )
        engine.run_turn(
            "查询近期公开资料",
            hard_deadline_monotonic=time.monotonic() + 2.0,
        )
        self.assertEqual(calls["count"], 0)
        # Deterministic fallback answer must still exist.
        result = engine.messages[-1]["content"]
        self.assertTrue(result.strip())

    def test_llm_client_forwards_per_call_timeout(self) -> None:
        seen: list[dict[str, object]] = []

        def create(**kwargs: object):
            seen.append(dict(kwargs))
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="ok",
                            tool_calls=[],
                        )
                    )
                ]
            )

        config = ModelConfig(
            name="tm",
            model="tm-model",
            base_url="https://example.test/v1",
            api_key_env="TM_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _c, _k: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(os.environ, {"TM_KEY": "k"}, clear=True):
            client.complete(
                [{"role": "user", "content": "hi"}],
                [],
                timeout=1.5,
            )
        self.assertEqual(seen[0]["timeout"], 1.5)

    def test_harness_passes_absolute_deadline_to_engine(self) -> None:
        captured: dict[str, object] = {}

        class FakeEngine:
            def __init__(self, *args, **kwargs) -> None:
                del args, kwargs
                self.messages = [{"role": "system", "content": "system"}]

            def run_turn(
                self,
                prompt,
                *,
                event_sink=None,
                hard_deadline_monotonic=None,
            ):
                del prompt, event_sink
                captured["deadline"] = hard_deadline_monotonic
                return AgentTurnResult(final_text="ok", events=())

        client = SimpleNamespace(
            models=(SimpleNamespace(base_url="https://bench.example/v1"),)
        )
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with patch("tuneagent.harness.AgentEngine", FakeEngine):
                start = time.monotonic()
                run_harness_prompt(
                    baseurl="https://bench.example/v1",
                    key="secret",
                    prompt="问题",
                    workspace=tmp,
                    llm_client=client,  # type: ignore[arg-type]
                )
                end = time.monotonic()
        deadline = captured["deadline"]
        self.assertIsInstance(deadline, float)
        assert isinstance(deadline, float)
        self.assertGreaterEqual(
            deadline - start,
            HARNESS_INTERNAL_HARD_TIMEOUT_SECONDS - 0.5,
        )
        self.assertLessEqual(
            deadline - end,
            HARNESS_INTERNAL_HARD_TIMEOUT_SECONDS + 0.5,
        )


if __name__ == "__main__":
    unittest.main()
