from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_image_inspect import (
    FakeHTTPResponse,
    FakeEngineLLM,
    IMAGE_URL,
    PNG_BYTES,
)
from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.image_inspect import inspect_image_evidence
from tuneagent.agent.image_variants import image_url_variants
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMCompletion,
    ModelConfig,
    VISION_MAX_TOKENS,
    VISION_MAX_TOKENS_ENV,
    configured_vision_max_tokens,
)
from tuneagent.agent.tool_executor import (
    INSPECT_IMAGE_TOOL,
    MusicToolExecutor,
)
from tuneagent.harness import HARNESS_AGENT_LIMITS
from tuneagent.platforms.web_fetch import _extract_html_page

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class VisionTokenBudgetTests(unittest.TestCase):
    def test_default_vision_token_budget_is_raised(self) -> None:
        self.assertGreaterEqual(VISION_MAX_TOKENS, 4096)

    def test_env_override_and_ceiling(self) -> None:
        with patch.dict(os.environ, {VISION_MAX_TOKENS_ENV: "6144"}, clear=True):
            self.assertEqual(configured_vision_max_tokens(), 6144)
        with patch.dict(
            os.environ,
            {VISION_MAX_TOKENS_ENV: "999999"},
            clear=True,
        ):
            self.assertEqual(configured_vision_max_tokens(), 16384)
        with patch.dict(
            os.environ,
            {VISION_MAX_TOKENS_ENV: "invalid"},
            clear=True,
        ):
            self.assertEqual(configured_vision_max_tokens(), VISION_MAX_TOKENS)

    def test_complete_vision_uses_configured_max_tokens(self) -> None:
        captured: dict[str, object] = {}

        def create(**kwargs: object):
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"answer":"ok","confidence":0.9}'
                        ),
                        finish_reason="stop",
                    )
                ]
            )

        config = ModelConfig(
            name="vm",
            model="vm",
            base_url="https://example.test/v1",
            api_key_env="VM_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _c, _k: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {VISION_MAX_TOKENS_ENV: "6144", "VM_KEY": "k"},
            clear=True,
        ):
            client.complete_vision("https://example.com/chart.png", "读取")
        self.assertEqual(captured["max_tokens"], 6144)


class InspectImageArgumentTests(unittest.TestCase):
    def test_tool_schema_allows_urls_without_required_url(self) -> None:
        parameters = INSPECT_IMAGE_TOOL["function"]["parameters"]
        self.assertNotIn("url", parameters.get("required", []))
        self.assertIn("urls", parameters["properties"])

    def test_engine_accepts_urls_only_arguments(self) -> None:
        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return LLMCompletion(
                    content="",
                    tool_calls=(
                        SimpleNamespace(
                            id="img-1",
                            name="inspect_image",
                            arguments_json=(
                                '{"urls":["' + IMAGE_URL + '"],'
                                '"question":"读取数字"}'
                            ),
                        ),
                    ),
                    model_name="fake",
                )
            return LLMCompletion(
                content="读取结果：VISION-7391",
                tool_calls=(),
                model_name="fake",
            )

        vision_completion = SimpleNamespace(
            content='{"answer":"VISION-7391","confidence":0.95}',
            reasoning_content="",
            model_name="vision-fake",
        )
        llm = FakeEngineLLM(
            handler,
            vision_completion=vision_completion,
        )
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=HARNESS_AGENT_LIMITS,
        )
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES),
            ),
        ):
            result = engine.run_turn(
                f"请读取这张图片中的数字：{IMAGE_URL}"
            )
        self.assertEqual(result.grounding_violations, ())
        self.assertIn("VISION-7391", result.final_text)
        self.assertEqual(llm.vision_calls, 1)
        image_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        ]
        self.assertEqual(len(image_steps), 1)
        self.assertNotEqual(image_steps[0].get("blocked"), "invalid_image_url")


    def test_engine_accepts_high_resolution_variant_of_candidate(self) -> None:
        middle = "http://wx1.sinaimg.cn/middle/abc.jpg"
        large = "http://wx1.sinaimg.cn/large/abc.jpg"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return LLMCompletion(
                    content="",
                    tool_calls=(
                        SimpleNamespace(
                            id="img-large",
                            name="inspect_image",
                            arguments_json=(
                                '{"url":"' + large + '","question":"读取"}'
                            ),
                        ),
                    ),
                    model_name="fake",
                )
            return LLMCompletion(
                content="读取完成 VISION-7391",
                tool_calls=(),
                model_name="fake",
            )

        llm = FakeEngineLLM(
            handler,
            vision_completion=SimpleNamespace(
                content='{"answer":"VISION-7391","confidence":0.95}',
                reasoning_content="",
                model_name="vision-fake",
            ),
        )
        engine = AgentEngine(
            llm,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
            limits=HARNESS_AGENT_LIMITS,
        )
        opened: list[str] = []

        def open_url(url, **_kwargs):
            opened.append(str(url))
            return FakeHTTPResponse(PNG_BYTES, final_url=str(url))

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=open_url,
            ),
        ):
            result = engine.run_turn(f"请读取这张图片：{middle}")
        self.assertEqual(llm.vision_calls, 1)
        self.assertIn("VISION-7391", result.final_text)
        image_steps = [
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        ]
        self.assertEqual(len(image_steps), 1)
        self.assertNotEqual(image_steps[0].get("blocked"), "image_not_relevant")
        self.assertTrue(image_steps[0].get("ok"))


class GenericImageSourceTests(unittest.TestCase):
    def test_unknown_host_keeps_only_original_url(self) -> None:
        url = "https://cdn.example.com/photo.jpg"
        self.assertEqual(image_url_variants(url), [url])
        self.assertEqual(image_url_variants(""), [])

    def test_srcset_prefers_largest_candidate_before_src(self) -> None:
        html = (
            "<html><body>"
            '<img src="/small.jpg" '
            'srcset="/small.jpg 320w, /large.jpg 1280w, /mid.jpg 640w" '
            'alt="chart">'
            "</body></html>"
        )
        parsed = _extract_html_page(html, "https://example.com/page")
        urls = [item["url"] for item in parsed.assets]
        self.assertIn("https://example.com/large.jpg", urls)
        self.assertLess(
            urls.index("https://example.com/large.jpg"),
            urls.index("https://example.com/small.jpg"),
        )

    def test_inspect_image_prefers_high_resolution_candidate(self) -> None:
        opened: list[str] = []
        small = "http://wx1.sinaimg.cn/middle/abc.jpg"
        large = "http://wx1.sinaimg.cn/large/abc.jpg"

        def open_url(url, **_kwargs):
            opened.append(str(url))
            return FakeHTTPResponse(PNG_BYTES, final_url=str(url))

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=open_url,
            ),
        ):
            result = inspect_image_evidence(
                url=small,
                question="读取",
                vision_client=SimpleNamespace(
                    complete_vision=lambda *a, **k: LLMCompletion(
                        content='{"answer":"ok","confidence":0.9}',
                        tool_calls=(),
                        model_name="fake",
                    )
                ),
            )
        self.assertTrue(result["ok"])
        self.assertEqual(opened[0], large)


if __name__ == "__main__":
    unittest.main()
