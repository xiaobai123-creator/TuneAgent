from __future__ import annotations

import base64
import json
import os
import socket
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.playbook_registry import (
    build_system_prompt,
    load_playbook,
)
from tuneagent.agent.grounding import check_grounded
from tuneagent.agent.research import AgentLimits
from tuneagent.agent.image_inspect import (
    MAX_IMAGE_BYTES,
    MAX_VISION_IMAGE_REFERENCE_CHARS,
    _upgrade_image_url,
    fetch_image_safe,
    inspect_image_evidence,
    parse_vision_content,
)
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMClientError,
    LLMCompletion,
    ModelConfig,
    ToolCall,
    VISION_MAX_TOKENS,
    VISION_SYSTEM_PROMPT,
)
from tuneagent.agent.tool_executor import (
    INSPECT_IMAGE_TOOL,
    MusicToolExecutor,
)
from tuneagent.harness import (
    HARNESS_AGENT_LIMITS,
    HARNESS_KEY_ENV,
    build_trace,
    run_harness_prompt,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"VISION-7391-minimal-image-evidence-probe"
)
PNG_BASE64 = base64.b64encode(PNG_BYTES).decode("ascii")
IMAGE_URL = "https://example.com/chart.png"
REPORT_URL = "https://example.com/report"


class FakeHTTPResponse:
    def __init__(
        self,
        payload: bytes,
        content_type: str = "image/png",
        *,
        status: int = 200,
        final_url: str = IMAGE_URL,
        content_length: int | None = None,
    ) -> None:
        self.payload = payload
        self.status = status
        self.final_url = final_url
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def read(self, size: int = -1) -> bytes:
        return self.payload[:size]

    def geturl(self) -> str:
        return self.final_url

    def __enter__(self) -> FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class RecordingVisionClient:
    def __init__(
        self,
        content: str = '{"answer":"VISION-7391","confidence":0.93}',
        *,
        error: Exception | None = None,
    ) -> None:
        self.content = content
        self.error = error
        self.references: list[str] = []
        self.questions: list[str] = []

    def complete_vision(
        self,
        image_reference: str,
        question: str = "",
    ) -> LLMCompletion:
        self.references.append(image_reference)
        self.questions.append(question)
        if self.error is not None:
            raise self.error
        return LLMCompletion(
            content=self.content,
            tool_calls=(),
            model_name="vision-fake",
        )


class FakeEngineLLM:
    def __init__(
        self,
        handler,
        *,
        vision_completion: object | None = None,
        vision_error: Exception | None = None,
        base_url: str = "https://bench.example/v1",
    ) -> None:
        self.handler = handler
        self.vision_completion = vision_completion or LLMCompletion(
            content='{"answer":"VISION-7391","confidence":0.91}',
            tool_calls=(),
            model_name="vision-fake",
        )
        self.vision_error = vision_error
        self.base_url = base_url
        self.models = (SimpleNamespace(base_url=base_url),)
        self.complete_calls = 0
        self.vision_calls = 0
        self.complete_tools_seen: list[list[dict[str, object]]] = []
        self.vision_references: list[str] = []
        self.snapshots: list[list[dict[str, object]]] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="harness-bench")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del on_switch
        self.complete_calls += 1
        self.complete_tools_seen.append(list(tools))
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
        return self.handler(self.complete_calls, messages, tools)

    def complete_vision(
        self,
        image_reference: str,
        question: str = "",
    ):
        del question
        self.vision_calls += 1
        self.vision_references.append(image_reference)
        if self.vision_error is not None:
            raise self.vision_error
        return self.vision_completion


def _tool_call(
    call_id: str,
    name: str,
    arguments: dict[str, object],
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


def _getaddrinfo(address: str):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]


def _report_html() -> bytes:
    return (
        "<html><head><title>Report</title></head><body><article>"
        "<p>This public report contains enough visible body text for the "
        "web fetch evidence threshold, but the requested chart value is "
        "missing from the prose.</p>"
        '<img src="/chart.png" alt="chart">'
        "</article></body></html>"
    ).encode("utf-8")


def _weibo_ranking_post_html() -> bytes:
    return (
        "<html><head><title>微博互动榜</title></head><body><article>"
        "<p>这是一条微博榜单讨论帖的普通正文，作者只介绍了活动背景、参与方式"
        "和统计口径，没有把完整名单写进正文。榜单内容以配图形式发布，需要"
        "读取图片才能获得具体名单。</p>"
        '<img src="/ranking.png" alt="互动榜配图">'
        "</article></body></html>"
    ).encode("utf-8")


class LLMVisionRequestTests(unittest.TestCase):
    def test_complete_vision_accepts_url_and_base64_and_ignores_reasoning(
        self,
    ) -> None:
        requests: list[dict[str, object]] = []

        def create(**kwargs: object):
            requests.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                '{"answer":"VISION-7391","confidence":0.92}'
                            ),
                            reasoning_content="SECRET-REASONING-CONTENT",
                        )
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        references = (
            IMAGE_URL,
            f"data:image/png;base64,{PNG_BASE64}",
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            for reference in references:
                with self.subTest(reference=reference[:20]):
                    completion = client.complete_vision(
                        reference,
                        "读取图片文字",
                    )
                    self.assertIn("VISION-7391", completion.content)
                    self.assertNotIn(
                        "SECRET-REASONING-CONTENT",
                        completion.content,
                    )

        self.assertEqual(len(requests), 2)
        for request, reference in zip(requests, references):
            self.assertGreaterEqual(
                int(request["max_tokens"]),
                VISION_MAX_TOKENS,
            )
            self.assertEqual(request["temperature"], 0.0)
            messages = request["messages"]
            self.assertIn("图例", messages[0]["content"])
            content = messages[1]["content"]
            self.assertEqual(
                content[1],
                {
                    "type": "image_url",
                    "image_url": {"url": reference},
                },
            )
            serialized = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn("sk-secret-vision-key", serialized)

    def test_complete_vision_falls_back_to_answer_confidence_json_in_reasoning(
        self,
    ) -> None:
        secret = "SECRET-REASONING-OUTSIDE-JSON"

        def create(**kwargs: object):
            del kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            reasoning_content=(
                                f"{secret} "
                                '{"answer":"VISION-7391","confidence":0.84,'
                                '"scratch":"SECRET-JSON-FIELD"} trailing'
                            ),
                        ),
                        finish_reason="length",
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            completion = client.complete_vision(IMAGE_URL, "读取图片文字")

        self.assertEqual(
            json.loads(completion.content),
            {"answer": "VISION-7391", "confidence": 0.84},
        )
        self.assertNotIn(secret, completion.content)
        self.assertNotIn("SECRET-JSON-FIELD", completion.content)

    def test_complete_vision_reports_length_without_unreadable_misreport(
        self,
    ) -> None:
        create_calls = 0
        secret = "SECRET-REASONING-WITHOUT-JSON"

        def create(**kwargs: object):
            nonlocal create_calls
            create_calls += 1
            del kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="length",
                        message=SimpleNamespace(
                            content="",
                            reasoning_content=f"{secret} still reasoning",
                        ),
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            with self.assertRaises(LLMClientError) as raised:
                client.complete_vision(IMAGE_URL, "读取图表")

        message = str(raised.exception)
        self.assertEqual(create_calls, 1)
        self.assertIn("finish_reason=length", message)
        self.assertIn(f"max_tokens={VISION_MAX_TOKENS}", message)
        self.assertNotIn("无法辨认", message)
        self.assertNotIn(secret, message)

    def test_complete_vision_records_unsupported_max_tokens_without_retry(
        self,
    ) -> None:
        create_calls = 0

        def create(**kwargs: object):
            nonlocal create_calls
            create_calls += 1
            del kwargs
            raise ValueError("Unsupported parameter: max_tokens")

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            with self.assertRaises(LLMClientError) as raised:
                client.complete_vision(IMAGE_URL, "读取图表")

        message = str(raised.exception)
        self.assertEqual(create_calls, 1)
        self.assertIn(f"max_tokens={VISION_MAX_TOKENS}", message)
        self.assertIn("未自动重试", message)

    def test_complete_vision_rejects_reasoning_without_valid_json(
        self,
    ) -> None:
        secret = "SECRET-REASONING-MUST-NOT-LEAK"

        def create(**kwargs: object):
            del kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            reasoning_content=(
                                f"{secret} answer=VISION-7391 confidence=0.9"
                            ),
                        )
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            with self.assertRaises(LLMClientError) as raised:
                client.complete_vision(IMAGE_URL, "读取图片文字")

        message = str(raised.exception)
        self.assertIn("reasoning_content", message)
        self.assertIn("合法 JSON", message)
        self.assertNotIn(secret, message)
        self.assertNotIn("VISION-7391", message)

    def test_complete_vision_redacts_key_and_image_data_on_error(self) -> None:
        secret = "sk-secret-vision-key"
        error_text = (
            f"invalid request Authorization: Bearer {secret} "
            f"data:image/png;base64,{PNG_BASE64}"
        )

        def create(**kwargs: object):
            del kwargs
            raise ValueError(error_text)

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": secret},
            clear=True,
        ):
            with self.assertRaises(LLMClientError) as raised:
                client.complete_vision(IMAGE_URL, "读取文字")

        message = str(raised.exception)
        self.assertNotIn(secret, message)
        self.assertNotIn(PNG_BASE64, message)
        self.assertNotIn("data:image", message)


class ImageInspectionTests(unittest.TestCase):
    def test_visual_prompts_require_generic_point_by_point_reading(
        self,
    ) -> None:
        turn_prompt, active = build_system_prompt(
            "请读取这张折线图，逐点比较曲线在整数数据点上的高低关系"
        )
        self.assertIn("visual_evidence", active)
        visual_prompt = load_playbook("visual_evidence").content
        for prompt in (visual_prompt, VISION_SYSTEM_PROMPT, INSPECT_IMAGE_TOOL["function"]["description"]):
            with self.subTest(prompt=prompt[:80]):
                self.assertIn("图例", prompt)
                self.assertIn("坐标轴", prompt)
        for prompt in (visual_prompt, VISION_SYSTEM_PROMPT):
            self.assertIn("无法辨认", prompt)
            self.assertNotIn("锦鲤", prompt)
            self.assertNotIn("橙捏", prompt)
            self.assertNotIn("epoch 1", prompt)
        self.assertIn("逐点", visual_prompt)
        self.assertIn("不能只返回图例和坐标轴", visual_prompt)
        self.assertIn("改写成", visual_prompt)
        self.assertIn("未找到", visual_prompt)
        self.assertIn("visual_evidence", active)
        self.assertIn("逐点", turn_prompt)
        finalization = AgentEngine._finalization_instruction(
            "model_finished",
            "完成",
        )
        self.assertIn(
            "视觉请求失败、截断或解析诊断必须原样说明，"
            "不得改写成“未找到”",
            finalization,
        )

    def test_upgrade_image_url_sina_sizes(self) -> None:
        self.assertEqual(
            _upgrade_image_url("http://wx1.sinaimg.cn/middle/abc.jpg"),
            [
                "http://wx1.sinaimg.cn/large/abc.jpg",
                "http://wx1.sinaimg.cn/middle/abc.jpg",
            ],
        )
        self.assertEqual(
            _upgrade_image_url("https://tvax4.sinaimg.cn/thumbnail/abc.png"),
            [
                "https://tvax4.sinaimg.cn/large/abc.png",
                "https://tvax4.sinaimg.cn/thumbnail/abc.png",
            ],
        )
        self.assertEqual(
            _upgrade_image_url("https://wx1.sinaimg.com/small/abc.webp")[0],
            "https://wx1.sinaimg.com/large/abc.webp",
        )
        self.assertEqual(
            _upgrade_image_url("https://wx1.sinaimg.com/bmiddle/abc.jpg")[0],
            "https://wx1.sinaimg.com/large/abc.jpg",
        )
        # 已较大的档位不升级
        for url in (
            "https://wx1.sinaimg.cn/large/abc.jpg",
            "https://wx1.sinaimg.cn/orj360/abc.jpg",
            "https://wx1.sinaimg.cn/mw690/abc.jpg",
        ):
            self.assertEqual(_upgrade_image_url(url), [url])
        # 非新浪域名不升级
        self.assertEqual(
            _upgrade_image_url("https://example.com/middle/abc.jpg"),
            ["https://example.com/middle/abc.jpg"],
        )

    def test_upgrades_sina_middle_to_large_with_fallback(self) -> None:
        middle = "http://wx1.sinaimg.cn/middle/abc.jpg"
        large = "http://wx1.sinaimg.cn/large/abc.jpg"

        def open_side_effect(url: str, **kwargs: object):
            del kwargs
            if url == middle:
                raise OSError("404 not found")
            return FakeHTTPResponse(PNG_BYTES, final_url=large)

        vision = RecordingVisionClient()
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=open_side_effect,
            ),
        ):
            result = inspect_image_evidence(
                url=middle,
                question="读取榜单第一名昵称",
                vision_client=vision,
                request_mode="url",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["final_url"], large)
        self.assertEqual(vision.references, [large])

    def test_length_truncation_is_not_reported_as_unreadable(self) -> None:
        def create(**kwargs: object):
            del kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="length",
                        message=SimpleNamespace(
                            content="",
                            reasoning_content="reasoning without final JSON",
                        ),
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        vision_client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url"
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES),
            ),
            patch.dict(
                os.environ,
                {"VISION_PROBE_KEY": "sk-secret-vision-key"},
                clear=True,
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                question="读取图表",
                vision_client=vision_client,
            )

        self.assertFalse(result["ok"])
        self.assertIn("finish_reason=length", result["error"])
        self.assertIn(f"max_tokens={VISION_MAX_TOKENS}", result["error"])
        self.assertNotIn("无法辨认", result["error"])

    def test_supports_url_and_base64_request_modes(self) -> None:
        for mode in ("url", "base64"):
            with self.subTest(mode=mode):
                vision = RecordingVisionClient()
                calls: list[int] = []
                with (
                    patch(
                        "tuneagent.platforms.web_fetch._validate_remote_url"
                    ),
                    patch(
                        "tuneagent.platforms.web_fetch._open_url",
                        return_value=FakeHTTPResponse(PNG_BYTES),
                    ),
                ):
                    result = inspect_image_evidence(
                        url=IMAGE_URL,
                        question="读取图片文字",
                        vision_client=vision,
                        request_mode=mode,
                        on_model_call=lambda: calls.append(1),
                    )

                self.assertTrue(result["ok"])
                self.assertEqual(result["image_url"], IMAGE_URL)
                self.assertEqual(result["final_url"], IMAGE_URL)
                self.assertEqual(result["answer"], "VISION-7391")
                self.assertEqual(result["evidence_type"], "visual")
                self.assertGreater(result["confidence"], 0.8)
                self.assertEqual(calls, [1])
                self.assertEqual(len(vision.references), 1)
                if mode == "url":
                    self.assertEqual(vision.references[0], IMAGE_URL)
                else:
                    self.assertTrue(
                        vision.references[0].startswith(
                            "data:image/png;base64,"
                        )
                    )
                serialized = json.dumps(result, ensure_ascii=False)
                self.assertNotIn(PNG_BASE64, serialized)
                self.assertNotIn("data:image/", serialized)

    def test_parse_vision_content_handles_fence_and_unreadable(self) -> None:
        fenced = (
            "```json\n"
            '{"answer":"VISION-7391","confidence":0.88}\n'
            "```"
        )
        answer, confidence = parse_vision_content(fenced)
        self.assertEqual(answer, "VISION-7391")
        self.assertEqual(confidence, 0.88)

        unreadable, low_confidence = parse_vision_content(
            '{"answer":"无法辨认","confidence":0.99}'
        )
        self.assertEqual(unreadable, "无法辨认")
        self.assertLessEqual(low_confidence, 0.2)

    def test_rejects_private_network_and_revalidates_final_url(self) -> None:
        with patch(
            "tuneagent.platforms.web_fetch.socket.getaddrinfo",
            return_value=_getaddrinfo("10.0.0.8"),
        ):
            image, error = fetch_image_safe(
                "https://public-looking.example/a.png"
            )
        self.assertIsNone(image)
        self.assertIn("私网", error)

        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url",
                side_effect=[
                    None,
                    ValueError("拒绝访问私网、回环或云元数据地址"),
                ],
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(
                    PNG_BYTES,
                    final_url="http://127.0.0.1/image.png",
                ),
            ),
        ):
            image, error = fetch_image_safe(IMAGE_URL)
        self.assertIsNone(image)
        self.assertIn("私网", error)

    def test_rejects_large_unsupported_and_mismatched_images(self) -> None:
        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url"
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES + b"x" * 100),
            ),
            patch(
                "tuneagent.agent.image_inspect.MAX_IMAGE_BYTES",
                32,
            ),
        ):
            image, error = fetch_image_safe(IMAGE_URL)
        self.assertIsNone(image)
        self.assertIn("大小上限", error)

        for payload, content_type, expected in (
            (b"<svg></svg>", "image/svg+xml", "仅支持"),
            (b"GIF89a12345", "image/png", "不匹配"),
        ):
            with self.subTest(content_type=content_type):
                with (
                    patch(
                        "tuneagent.platforms.web_fetch._validate_remote_url"
                    ),
                    patch(
                        "tuneagent.platforms.web_fetch._open_url",
                        return_value=FakeHTTPResponse(
                            payload,
                            content_type,
                        ),
                    ),
                ):
                    image, error = fetch_image_safe(IMAGE_URL)
                self.assertIsNone(image)
                self.assertIn(expected, error)

    def test_rejects_oversized_base64_request_and_redacts_errors(self) -> None:
        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url"
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES),
            ),
            patch(
                "tuneagent.agent.image_inspect."
                "MAX_VISION_IMAGE_REFERENCE_CHARS",
                16,
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                vision_client=RecordingVisionClient(),
                request_mode="base64",
            )
        self.assertFalse(result["ok"])
        self.assertIn("base64", result["error"])

        vision = RecordingVisionClient(
            error=RuntimeError(
                "provider echoed "
                f"data:image/png;base64,{PNG_BASE64}"
            )
        )
        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url"
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES),
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                vision_client=vision,
                request_mode="base64",
            )
        self.assertFalse(result["ok"])
        self.assertIn("[REDACTED_IMAGE_DATA]", result["error"])
        self.assertNotIn(PNG_BASE64, result["error"])
        self.assertNotIn("data:image", result["error"])

    def test_max_image_bytes_matches_module_contract(self) -> None:
        self.assertGreaterEqual(MAX_IMAGE_BYTES, 1024 * 1024)
        self.assertGreater(MAX_VISION_IMAGE_REFERENCE_CHARS, MAX_IMAGE_BYTES)


class ImageEngineTests(unittest.TestCase):
    def _run(
        self,
        handler,
        *,
        user_text: str,
        vision_completion: object | None = None,
        vision_error: Exception | None = None,
        limits=HARNESS_AGENT_LIMITS,
        open_side_effect=None,
    ):
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        llm = FakeEngineLLM(
            handler,
            vision_completion=vision_completion,
            vision_error=vision_error,
        )
        engine = AgentEngine(llm, tools, limits=limits)
        events: list[object] = []
        patch_kwargs = {}
        if open_side_effect is None:
            open_side_effect = FakeHTTPResponse(PNG_BYTES)
        patch_kwargs["return_value"] = open_side_effect
        if isinstance(open_side_effect, list):
            patch_kwargs = {"side_effect": open_side_effect}
        with (
            patch(
                "tuneagent.platforms.web_fetch._validate_remote_url"
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                **patch_kwargs,
            ),
        ):
            result = engine.run_turn(user_text, event_sink=events.append)
        return result, llm, events

    def test_visual_failure_diagnostic_is_preserved_in_final_answer(
        self,
    ) -> None:
        diagnostic = (
            "视觉响应 content 为空，且 reasoning_content 中未找到"
            "包含 answer/confidence 的合法 JSON"
            f"（finish_reason=length，max_tokens={VISION_MAX_TOKENS}）"
        )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": IMAGE_URL},
                    )
                )
            return _completion(content="未找到相关图片内容。")

        result, llm, _events = self._run(
            handler,
            user_text=f"请读取图表 {IMAGE_URL}",
            vision_error=LLMClientError(diagnostic),
        )

        self.assertEqual(llm.vision_calls, 1)
        self.assertIn("图片视觉读取诊断（不等同于“未找到”）", result.final_text)
        self.assertIn("finish_reason=length", result.final_text)
        self.assertIn(f"max_tokens={VISION_MAX_TOKENS}", result.final_text)

    def test_inspect_image_returns_visual_evidence_and_keeps_payload_out_of_messages(
        self,
    ) -> None:
        secret_reasoning = "REASONING-CONTENT-MUST-NOT-LEAK"
        vision_completion = SimpleNamespace(
            content='{"answer":"VISION-7391","confidence":0.91}',
            reasoning_content=secret_reasoning,
            model_name="vision-fake",
        )
        user_text = f"请读取这张榜单截图中的数字：{IMAGE_URL}"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {
                            "url": IMAGE_URL,
                            "question": "读取榜单截图中的数字",
                        },
                    )
                )
            return _completion(
                content=(
                    "VISION-7391。证据来自图片，而不是网页正文。"
                    f"来源：{IMAGE_URL}"
                )
            )

        result, llm, _events = self._run(
            handler,
            user_text=user_text,
            vision_completion=vision_completion,
        )

        self.assertEqual(llm.vision_calls, 1)
        self.assertTrue(
            llm.vision_references[0].startswith(
                "data:image/png;base64,"
            )
        )
        self.assertIn("VISION-7391", result.final_text)
        self.assertIn(IMAGE_URL, result.final_text)
        self.assertNotIn(secret_reasoning, result.final_text)
        self.assertNotIn(PNG_BASE64, result.final_text)
        self.assertNotIn("data:image/", result.final_text)
        self.assertEqual(result.grounding_violations, ())
        self.assertEqual(
            check_grounded(result.final_text, result.research_trace, user_text),
            (),
        )
        image_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        )
        self.assertEqual(image_step["outcome"], "success")
        self.assertEqual(image_step["evidence_type"], "visual")
        self.assertEqual(image_step["confidence"], 0.91)
        stop = result.research_trace[-1]
        self.assertEqual(stop["valid_content_count"], 0)
        self.assertEqual(stop["visual_evidence_count"], 1)
        self.assertEqual(stop["image_inspection_calls"], 1)
        self.assertEqual(stop["vision_model_calls"], 1)

        tool_messages = [
            json.loads(message["content"])
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        ]
        inspect_result = tool_messages[-1]
        self.assertEqual(inspect_result["answer"], "VISION-7391")
        self.assertEqual(inspect_result["image_url"], IMAGE_URL)
        serialized = json.dumps(llm.snapshots, ensure_ascii=False)
        self.assertNotIn(secret_reasoning, serialized)
        self.assertNotIn(PNG_BASE64, serialized)
        self.assertNotIn("data:image/", serialized)

    def test_non_image_intent_blocks_unrelated_and_body_available_images(
        self,
    ) -> None:
        def unrelated_handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": "https://unrelated.example/random.png"},
                    )
                )
            return _completion(content="仅依据正文回答。")

        unrelated, llm, _events = self._run(
            unrelated_handler,
            user_text="Python 最新稳定版是多少",
        )
        self.assertEqual(llm.vision_calls, 0)
        blocked = next(
            step
            for step in unrelated.research_trace
            if step.get("type") == "inspect_image"
        )
        self.assertEqual(blocked["blocked"], "image_not_relevant")

        html_response = FakeHTTPResponse(
            _report_html(),
            "text/html; charset=utf-8",
            final_url=REPORT_URL,
        )
        image_response = FakeHTTPResponse(
            PNG_BYTES,
            final_url="https://example.com/chart.png",
        )

        def body_handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-report",
                        "web_fetch",
                        {"url": REPORT_URL},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": "https://example.com/chart.png"},
                    )
                )
            return _completion(content="报告正文已经给出结论。")

        body_result, body_llm, _events = self._run(
            body_handler,
            user_text=f"请核实 {REPORT_URL} 中的数值",
            open_side_effect=[html_response, image_response],
        )
        self.assertEqual(body_llm.vision_calls, 0)
        blocked = next(
            step
            for step in body_result.research_trace
            if step.get("type") == "inspect_image"
        )
        self.assertEqual(blocked["blocked"], "body_available")

    def test_relevant_fetched_asset_allows_targeted_missing_field_question(
        self,
    ) -> None:
        html_response = FakeHTTPResponse(
            _report_html(),
            "text/html; charset=utf-8",
            final_url=REPORT_URL,
        )
        image_response = FakeHTTPResponse(
            PNG_BYTES,
            final_url="https://example.com/chart.png",
        )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-report",
                        "web_fetch",
                        {"url": REPORT_URL},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {
                            "url": "https://example.com/chart.png",
                            "question": "正文缺少图表中的关键数值，请读取",
                        },
                    )
                )
            return _completion(
                content=(
                    "图表显示 VISION-7391。"
                    "来源：https://example.com/chart.png"
                )
            )

        result, llm, _events = self._run(
            handler,
            user_text=f"请核实 {REPORT_URL} 中的数值",
            open_side_effect=[html_response, image_response],
        )

        self.assertEqual(llm.vision_calls, 1)
        self.assertEqual(result.research_trace[-1]["visual_evidence_count"], 1)
        self.assertEqual(result.research_trace[-1]["valid_content_count"], 1)

    def test_ranking_social_post_without_list_text_allows_image_inspection(
        self,
    ) -> None:
        post_url = "https://weibo.com/1234567890/ranking-post"
        image_url = "https://weibo.com/ranking.png"
        html_response = FakeHTTPResponse(
            _weibo_ranking_post_html(),
            "text/html; charset=utf-8",
            final_url=post_url,
        )
        image_response = FakeHTTPResponse(
            PNG_BYTES,
            final_url=image_url,
        )

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "fetch-post",
                        "web_fetch",
                        {"url": post_url},
                    )
                )
            if call_number == 2:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": image_url},
                    )
                )
            return _completion(
                content=(
                    "VISION-7391。结论来自榜单帖配图。"
                    f"来源：{image_url}"
                )
            )

        result, llm, _events = self._run(
            handler,
            user_text=f"查一下这条微博互动榜前五名：{post_url}",
            open_side_effect=[html_response, image_response],
        )

        self.assertEqual(llm.vision_calls, 1)
        self.assertEqual(
            result.research_trace[-1]["visual_evidence_count"],
            1,
        )
        self.assertFalse(
            any(
                step.get("blocked") == "body_available"
                for step in result.research_trace
            )
        )
        image_step = next(
            step
            for step in result.research_trace
            if step.get("type") == "inspect_image"
        )
        self.assertEqual(image_step["outcome"], "success")
        fetch_tool_message = next(
            json.loads(message["content"])
            for message in llm.snapshots[1]
            if message["role"] == "tool"
        )
        guidance = fetch_tool_message["research"]["guidance"]
        self.assertIn("名单很可能是图片", guidance)
        self.assertIn("正文未含名单文字", guidance)

    def test_image_inspection_counts_against_harness_model_call_cap(
        self,
    ) -> None:
        def handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="最终答案。")
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": IMAGE_URL},
                    )
                )
            return _completion(
                _tool_call(
                    f"list-{call_number}",
                    "list_files",
                    {"path": "."},
                )
            )

        _result, llm, _events = self._run(
            handler,
            user_text=f"请读取截图 {IMAGE_URL}",
            limits=AgentLimits(
                max_tool_rounds=6,
                reserve_final_model_call=True,
            ),
        )

        self.assertEqual(llm.vision_calls, 1)
        self.assertEqual(llm.complete_calls, 5)
        self.assertEqual(
            llm.complete_calls + llm.vision_calls,
            6,
        )
        self.assertEqual(llm.complete_tools_seen[-1], [])

    def test_second_image_inspection_and_late_visual_call_are_blocked(
        self,
    ) -> None:
        def second_handler(call_number, messages, tools):
            del messages, tools
            if call_number <= 2:
                return _completion(
                    _tool_call(
                        f"image-{call_number}",
                        "inspect_image",
                        {"url": IMAGE_URL},
                    )
                )
            return _completion(content="只使用第一次图片证据。")

        result, llm, _events = self._run(
            second_handler,
            user_text=f"请读取截图 {IMAGE_URL}",
            limits=AgentLimits(
                max_tool_rounds=6,
                reserve_final_model_call=True,
            ),
        )
        self.assertEqual(llm.vision_calls, 1)
        self.assertTrue(
            any(
                step.get("blocked") == "max_image_inspections"
                for step in result.research_trace
            )
        )

        def late_handler(call_number, messages, tools):
            del messages
            if not tools:
                return _completion(content="保留最终回答。")
            if call_number <= 4:
                return _completion(
                    _tool_call(
                        f"list-{call_number}",
                        "list_files",
                        {"path": "."},
                    )
                )
            return _completion(
                _tool_call(
                    "late-image",
                    "inspect_image",
                    {"url": IMAGE_URL},
                )
            )

        late_result, late_llm, _events = self._run(
            late_handler,
            user_text=f"请读取截图 {IMAGE_URL}",
            limits=AgentLimits(
                max_tool_rounds=6,
                reserve_final_model_call=True,
            ),
        )
        self.assertEqual(late_llm.complete_calls, 6)
        self.assertEqual(late_llm.vision_calls, 0)
        self.assertTrue(
            any(
                step.get("blocked") == "image_model_budget"
                for step in late_result.research_trace
            )
        )

    def test_harness_trace_redacts_key_base64_and_reasoning(self) -> None:
        secret_key = "secret-harness-temp-key"
        secret_reasoning = "SECRET-VISION-REASONING"
        vision_completion = SimpleNamespace(
            content='{"answer":"VISION-7391","confidence":0.95}',
            reasoning_content=secret_reasoning,
            model_name="vision-fake",
        )
        prompt = f"请读取这张截图中的文字：{IMAGE_URL}"

        def handler(call_number, messages, tools):
            del messages, tools
            if call_number == 1:
                return _completion(
                    _tool_call(
                        "image-1",
                        "inspect_image",
                        {"url": IMAGE_URL},
                    )
                )
            return _completion(
                content=f"VISION-7391。来源：{IMAGE_URL}"
            )

        llm = FakeEngineLLM(
            handler,
            vision_completion=vision_completion,
            base_url="https://bench.example/v1",
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "tuneagent.platforms.web_fetch._validate_remote_url"
                ),
                patch(
                    "tuneagent.platforms.web_fetch._open_url",
                    return_value=FakeHTTPResponse(PNG_BYTES),
                ),
                patch.dict(
                    os.environ,
                    {HARNESS_KEY_ENV: secret_key},
                    clear=False,
                ),
            ):
                result = run_harness_prompt(
                    baseurl="https://bench.example/v1",
                    key=secret_key,
                    prompt=prompt,
                    workspace=tmp,
                    llm_client=llm,  # type: ignore[arg-type]
                )
            trace_text = result.trace_path.read_text(encoding="utf-8")

        self.assertIn("VISION-7391", result.answer)
        self.assertIn('"name":"inspect_image"', trace_text)
        self.assertNotIn(secret_key, trace_text)
        self.assertNotIn(secret_reasoning, trace_text)
        self.assertNotIn(PNG_BASE64, trace_text)
        self.assertNotIn("data:image/", trace_text)
        self.assertNotIn(secret_key, result.answer)
        self.assertNotIn(PNG_BASE64, result.answer)

    def test_build_trace_defensively_redacts_embedded_base64(self) -> None:
        messages = [
            {"role": "system", "content": "system"},
            {
                "role": "user",
                "content": f"inline data:image/png;base64,{PNG_BASE64}",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "inspect_image",
                            "arguments": "{}",
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": json.dumps(
                    {"ok": True, "image_base64": PNG_BASE64}
                ),
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace = build_trace(messages, Path(tmp) / "trace.jsonl")
            text = trace.read_text(encoding="utf-8")

        self.assertNotIn(PNG_BASE64, text)
        self.assertIn("[REDACTED_IMAGE_DATA]", text)


class MultiImageVisionTests(unittest.TestCase):
    def test_inspect_image_evidence_reads_multiple_urls_in_one_call(self) -> None:
        vision = RecordingVisionClient()
        calls: list[int] = []
        second_url = "https://example.com/list.png"
        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeHTTPResponse(PNG_BYTES),
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                urls=[second_url],
                question="找出名单",
                vision_client=vision,
                request_mode="base64",
                on_model_call=lambda: calls.append(1),
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["image_url"], IMAGE_URL)
        self.assertEqual(result["image_urls"], [IMAGE_URL, second_url])
        self.assertEqual(calls, [1])
        self.assertEqual(len(vision.references), 1)
        references = vision.references[0]
        self.assertIsInstance(references, list)
        self.assertEqual(len(references), 2)
        self.assertEqual(len(result["fetch_diagnostics"]), 2)

    def test_inspect_image_evidence_skips_failed_fetch_in_multi(self) -> None:
        vision = RecordingVisionClient()
        second_url = "https://example.com/list.png"

        def open_url(url, **_kwargs):
            if "list.png" in str(url):
                raise OSError("network down")
            return FakeHTTPResponse(PNG_BYTES)

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=open_url,
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                urls=[second_url],
                question="找出名单",
                vision_client=vision,
                request_mode="base64",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(len(result["fetch_diagnostics"]), 2)
        self.assertTrue(result["fetch_diagnostics"][0]["ok"])
        self.assertFalse(result["fetch_diagnostics"][1]["ok"])
        self.assertEqual(len(vision.references), 1)
        references = vision.references[0]
        self.assertTrue(references.startswith("data:image/png;base64,"))

    def test_inspect_image_evidence_fails_when_all_fetch_fail(self) -> None:
        vision = RecordingVisionClient()

        def open_url(_url, **_kwargs):
            raise OSError("network down")

        with (
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=open_url,
            ),
        ):
            result = inspect_image_evidence(
                url=IMAGE_URL,
                urls=["https://example.com/list.png"],
                question="找出名单",
                vision_client=vision,
                request_mode="base64",
            )

        self.assertFalse(result["ok"])
        self.assertIn("抓取失败", result["error"])
        self.assertEqual(vision.references, [])

    def test_complete_vision_accepts_multiple_references(self) -> None:
        captured: dict[str, object] = {}

        def create(**kwargs):
            captured["messages"] = kwargs["messages"]
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"answer":"名单","confidence":0.9}'
                        ),
                        finish_reason="stop",
                    )
                ]
            )

        config = ModelConfig(
            name="vision-model",
            model="deepseek-v4.1-flash",
            base_url="https://bench.example/v1",
            api_key_env="VISION_PROBE_KEY",
        )
        client = LLMClient(
            [config],
            client_factory=lambda _config, _key: SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )
        with patch.dict(
            os.environ,
            {"VISION_PROBE_KEY": "sk-secret-vision-key"},
            clear=True,
        ):
            completion = client.complete_vision(
                ["data:image/png;base64,AAAA", "data:image/png;base64,BBBB"],
                "找出名单",
            )

        user_content = captured["messages"][1]["content"]
        image_blocks = [
            block
            for block in user_content
            if block.get("type") == "image_url"
        ]
        self.assertEqual(len(image_blocks), 2)
        self.assertEqual(
            completion.content,
            '{"answer":"名单","confidence":0.9}',
        )

    def test_decorative_image_token_crop_and_default(self) -> None:
        from tuneagent.agent.research import _is_decorative_image

        self.assertTrue(
            _is_decorative_image(
                "https://tvax4.sinaimg.cn/crop.0.0.512.512.180/abc.jpg"
            )
        )
        self.assertTrue(
            _is_decorative_image(
                "https://n.sinaimg.cn/default/7bd4e141/20251230/sina.png"
            )
        )
        self.assertFalse(
            _is_decorative_image(
                "http://wx1.sinaimg.cn/middle/006y2Ctegy1ihuzebypk7j.jpg"
            )
        )
        self.assertFalse(
            _is_decorative_image(
                "http://wx4.sinaimg.cn/orj360/006y2Ctegy1ihuzebzs8cj.jpg"
            )
        )

    def test_register_image_inspection_attempt_many_counts_once(self) -> None:
        from tuneagent.agent.research import WebResearchState

        state = WebResearchState()
        state.register_image_inspection_attempt_many(
            ["https://a.com/1.jpg", "https://a.com/2.jpg"]
        )

        self.assertEqual(state.image_inspection_calls, 1)
        self.assertTrue(state.image_already_inspected("https://a.com/1.jpg"))
        self.assertTrue(state.image_already_inspected("https://a.com/2.jpg"))
        self.assertFalse(state.image_already_inspected("https://a.com/3.jpg"))

    def test_inspect_image_tool_exposes_urls_array(self) -> None:
        properties = INSPECT_IMAGE_TOOL["function"]["parameters"]["properties"]
        self.assertIn("urls", properties)
        self.assertEqual(properties["urls"]["type"], "array")
        self.assertEqual(properties["urls"]["items"], {"type": "string"})


if __name__ == "__main__":
    unittest.main()
