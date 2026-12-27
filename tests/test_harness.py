from __future__ import annotations

import io
import json
import os
import ssl
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tuneagent.harness import (
    HARNESS_AGENT_LIMITS,
    HARNESS_KEY_ENV,
    HARNESS_TOOL_DEFINITIONS,
    HarnessTaskResult,
    HarnessToolExecutor,
    build_trace,
    build_harness_client,
    main,
    parse_args,
    run_harness_prompt,
)
from tuneagent.agent.events import AgentEvent, AgentTurnResult, EventKind
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.platforms.firecrawl_fetch import (
    current_firecrawl_config,
)
from tuneagent.platforms.web_auth import current_web_auth_profile
from tuneagent.platforms.web_fetch import _trusted_proxy_policy


class HarnessArgumentTests(unittest.TestCase):
    def test_prompt_preserves_spaces_quotes_and_newlines(self) -> None:
        prompt = '第一行 "引号" 和空格\n![附件 1](https://example.com/a.png)'

        args = parse_args(
            [
                "--baseurl",
                "https://bench.example/v1",
                "--key",
                "secret",
                "prompt",
                prompt,
            ]
        )

        self.assertEqual(args.command, "prompt")
        self.assertEqual(args.prompt, prompt)


class HarnessToolTests(unittest.TestCase):
    def test_tool_definitions_are_limited_to_research_tools(self) -> None:
        names = [
            tool["function"]["name"]
            for tool in HARNESS_TOOL_DEFINITIONS
        ]

        self.assertEqual(
            names,
            [
                "read_file",
                "write_file",
                "list_files",
                "web_search",
                "web_fetch",
                "inspect_image",
            ],
        )
        self.assertNotIn("search_music", names)
        self.assertNotIn("download_song", names)
        self.assertNotIn("check_song_access", names)

    def test_file_tools_are_confined_to_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = HarnessToolExecutor(root)

            written = tools.execute(
                "write_file",
                {
                    "path": "reports/answer.txt",
                    "content": "42",
                    "description": "最终答案文件",
                },
            )
            read = tools.execute(
                "read_file",
                {"path": "reports/answer.txt"},
            )
            listed = tools.execute(
                "list_files",
                {"path": ".", "recursive": True},
            )
            outputs = tools.outputs()

        self.assertTrue(written.ok)
        self.assertEqual(read.content["content"], "42")
        self.assertEqual(listed.content["files"], ["reports/answer.txt"])
        self.assertEqual(
            outputs,
            [{"path": "reports/answer.txt", "content": "最终答案文件"}],
        )

    def test_file_tools_reject_parent_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools = HarnessToolExecutor(tmp)
            with self.assertRaisesRegex(ValueError, "工作目录"):
                tools.execute(
                    "write_file",
                    {"path": "../escape.txt", "content": "bad"},
                )


class HarnessTraceTests(unittest.TestCase):
    def test_trace_has_required_shape_and_attachment_placeholders(self) -> None:
        messages = [
            {"role": "system", "content": "system"},
            {
                "role": "user",
                "content": (
                    "读取附件 ![附件](https://signed.example/a.png)\n"
                    "[表格](https://signed.example/a.csv)"
                ),
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "web_fetch",
                            "arguments": '{"url":"https://example.com/a"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": '{"ok":true,"title":"A"}',
            },
            {"role": "assistant", "content": "最终答案"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace = build_trace(messages, Path(tmp) / "trace.jsonl")
            records = [
                json.loads(line)
                for line in trace.read_text(encoding="utf-8").splitlines()
            ]

        self.assertTrue(trace.is_absolute())
        self.assertEqual([item["seq"] for item in records], list(range(5)))
        self.assertEqual(records[0]["role"], "system")
        self.assertNotIn("signed.example", records[1]["content"])
        self.assertIn("![附件 1]", records[1]["content"])
        tool = next(item for item in records if item["role"] == "tool")
        self.assertEqual(tool["name"], "web_fetch")
        self.assertEqual(
            tool["arguments"],
            {"url": "https://example.com/a"},
        )
        self.assertEqual(tool["result"], {"ok": True, "title": "A"})

    def test_main_emits_hb_result_and_redacts_failure_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = (Path(tmp) / "trace.jsonl").resolve()
            trace.write_text("{}\n", encoding="utf-8")
            result = HarnessTaskResult(
                answer="42",
                outputs=[],
                trace_path=trace,
            )
            output = io.StringIO()
            with patch(
                "tuneagent.harness.run_harness_prompt",
                return_value=result,
            ):
                with redirect_stdout(output):
                    code = main(
                        [
                            "--baseurl",
                            "https://bench.example/v1",
                            "--key",
                            "top-secret",
                            "prompt",
                            "问题",
                        ]
                    )

        rendered = output.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("<hb_result>", rendered)
        self.assertIn("</hb_result>", rendered)
        payload = json.loads(
            rendered.split("<hb_result>", 1)[1].split("</hb_result>", 1)[0]
        )
        self.assertEqual(payload["answer"], "42")
        self.assertEqual(payload["trace"], str(trace))

        error_output = io.StringIO()
        with patch(
            "tuneagent.harness.run_harness_prompt",
            side_effect=RuntimeError("failed with top-secret"),
        ):
            with redirect_stderr(error_output):
                code = main(
                    [
                        "--baseurl",
                        "https://bench.example/v1",
                        "--key",
                        "top-secret",
                        "prompt",
                        "问题",
                    ]
                )
        self.assertEqual(code, 1)
        self.assertNotIn("top-secret", error_output.getvalue())
        self.assertIn("[REDACTED]", error_output.getvalue())

    def test_run_rejects_offline_fallback_result(self) -> None:
        def run_turn(prompt, *, event_sink=None, confirm_download=None):
            del prompt, confirm_download
            assert event_sink is not None
            event_sink(
                AgentEvent(
                    EventKind.OFFLINE_FALLBACK,
                    "online model failed",
                )
            )
            return AgentTurnResult(final_text="offline answer", events=())

        with tempfile.TemporaryDirectory() as tmp:
            with patch("tuneagent.harness.AgentEngine") as engine_cls:
                engine_cls.return_value.run_turn.side_effect = run_turn
                with self.assertRaisesRegex(RuntimeError, "拒绝提交"):
                    run_harness_prompt(
                        baseurl="https://bench.example/v1",
                        key="secret",
                        prompt="问题",
                        workspace=tmp,
                        llm_client=SimpleNamespace(
                            models=(
                                SimpleNamespace(
                                    base_url="https://bench.example/v1"
                                ),
                            )
                        ),  # type: ignore[arg-type]
                    )


class HarnessProtocolTests(unittest.TestCase):
    def test_firecrawl_context_uses_only_public_config_and_redacts_secrets(
        self,
    ) -> None:
        captured: dict[str, object] = {}
        firecrawl_key = "fc-PUBLIC-FIRECRAWL-SECRET"
        harness_key = "HARNESS-TEMP-MODEL-SECRET"
        weibo_cookie = "SUB=WEIBO-COOKIE-SECRET-1; SUBP=WEIBO-COOKIE-SECRET-2"
        proxy_user = "temporary-proxy-user"
        proxy_pass = "temporary-proxy-pass"

        class SecretTraceEngine:
            def __init__(self, *args, **kwargs) -> None:
                del args, kwargs
                self.messages = [
                    {"role": "system", "content": "system"},
                    {
                        "role": "assistant",
                        "content": "tool",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "web_fetch",
                                    "arguments": json.dumps(
                                        {"url": "https://example.com/page"}
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call-1",
                        "content": json.dumps(
                            {
                                "ok": False,
                                "error": (
                                    f"Authorization: Bearer {firecrawl_key}; "
                                    f"HTTP_PROXY=http://{proxy_user}:"
                                    f"{proxy_pass}@proxy.example; "
                                    f"temp={harness_key}; Cookie: {weibo_cookie}"
                                ),
                            },
                            ensure_ascii=False,
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": (
                            f"answer {firecrawl_key} {harness_key} "
                            f"{weibo_cookie} "
                            f"http://{proxy_user}:{proxy_pass}@proxy.example"
                        ),
                    },
                ]

            def run_turn(self, prompt, *, event_sink=None):
                del prompt, event_sink
                config = current_firecrawl_config()
                captured["config"] = config
                profile = current_web_auth_profile("https://weibo.com/post")
                captured["auth_profile"] = (
                    profile.platform if profile is not None else ""
                )
                return AgentTurnResult(
                    final_text=self.messages[-1]["content"],
                    events=(),
                )

        client = SimpleNamespace(
            models=(
                SimpleNamespace(base_url="https://bench.example/v1"),
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {
                        "FIRECRAWL_API_KEY": firecrawl_key,
                        "TUNEAGENT_FIRECRAWL_FALLBACK": "true",
                        "WEIBO_COOKIE": weibo_cookie,
                        "TUNEAGENT_HARNESS_TEMP_KEY": harness_key,
                        "HTTPS_PROXY": (
                            f"http://{proxy_user}:{proxy_pass}"
                            "@proxy.example:8080"
                        ),
                    },
                    clear=True,
                ),
                patch(
                    "tuneagent.harness.AgentEngine",
                    SecretTraceEngine,
                ),
            ):
                result = run_harness_prompt(
                    baseurl="https://bench.example/v1",
                    key="HARNESS-ARGUMENT-SECRET",
                    prompt="读取页面",
                    workspace=tmp,
                    llm_client=client,  # type: ignore[arg-type]
                )
            trace_text = result.trace_path.read_text(encoding="utf-8")

        self.assertEqual(captured["config"].api_key, firecrawl_key)
        self.assertTrue(captured["config"].fallback_enabled)
        self.assertEqual(captured["auth_profile"], "weibo")
        self.assertNotIn(firecrawl_key, repr(captured["config"]))
        self.assertNotIn("proxy", repr(captured["config"]).casefold())
        for secret in (
            firecrawl_key,
            harness_key,
            "WEIBO-COOKIE-SECRET-1",
            "WEIBO-COOKIE-SECRET-2",
            "HARNESS-ARGUMENT-SECRET",
            proxy_user,
            proxy_pass,
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, result.answer)
                self.assertNotIn(secret, trace_text)
        self.assertIn("[REDACTED]", trace_text)
        self.assertIn("[REDACTED]", result.answer)

    def test_run_enables_trusted_proxy_only_with_harness_proxy(self) -> None:
        seen_policy: list[bool] = []

        class PolicyEngine:
            def __init__(self, *args, **kwargs) -> None:
                del args, kwargs
                self.messages = [{"role": "system", "content": "system"}]

            def run_turn(self, prompt, *, event_sink=None):
                del prompt, event_sink
                seen_policy.append(_trusted_proxy_policy() is not None)
                return AgentTurnResult(final_text="answer", events=())

        llm = SimpleNamespace(
            models=(
                SimpleNamespace(base_url="https://bench.example/v1"),
            )
        )
        for proxy_env, expected in (
            (
                {"HTTPS_PROXY": "http://127.0.0.1:9"},
                True,
            ),
            ({}, False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.dict(os.environ, proxy_env, clear=True),
                    patch(
                        "tuneagent.harness.AgentEngine",
                        PolicyEngine,
                    ),
                ):
                    result = run_harness_prompt(
                        baseurl="https://bench.example/v1",
                        key="secret",
                        prompt="问题",
                        workspace=tmp,
                        llm_client=llm,  # type: ignore[arg-type]
                    )
            self.assertEqual(result.answer, "answer")
            self.assertEqual(seen_policy[-1], expected)

    def test_chat_request_uses_explicit_proxy_and_ca_bundle(self) -> None:
        requests_seen: list[tuple[str, str, str]] = []

        class ProxyHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests_seen.append(
                    (
                        self.command,
                        self.path,
                        self.headers.get("Authorization") or "",
                    )
                )
                payload = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": "deepseek-flash",
                                "object": "model",
                                "created": 0,
                                "owned_by": "platform",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                requests_seen.append(
                    (
                        self.command,
                        self.path,
                        self.headers.get("Authorization") or "",
                    )
                )
                payload = json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "proxied",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 1,
                            "completion_tokens": 1,
                            "total_tokens": 2,
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        proxy_url = f"http://127.0.0.1:{server.server_port}"
        baseurl = "http://platform.invalid/v1"
        ca_bundle = ssl.get_default_verify_paths().cafile
        if not ca_bundle:
            server.shutdown()
            server.server_close()
            self.skipTest("系统没有可用于测试的 CA bundle")

        from openai import DefaultHttpxClient

        try:
            with patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": proxy_url,
                    "HTTPS_PROXY": proxy_url,
                    "REQUESTS_CA_BUNDLE": ca_bundle,
                    "HARNESS_BENCH_MODEL": "",
                },
                clear=False,
            ):
                with patch(
                    "tuneagent.harness.ssl.create_default_context",
                    wraps=ssl.create_default_context,
                ) as ca_factory:
                    with patch(
                        "openai.DefaultHttpxClient",
                        wraps=DefaultHttpxClient,
                    ) as http_client_factory:
                        client = build_harness_client(
                            baseurl,
                            "temporary-key",
                        )
                        result = client.complete(
                            [{"role": "user", "content": "hello"}],
                            [],
                        )
                os.environ.pop(HARNESS_KEY_ENV, None)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(result.content, "proxied")
        self.assertEqual(ca_factory.call_count, 2)
        for call in ca_factory.call_args_list:
            self.assertEqual(call.kwargs["cafile"], ca_bundle)
        self.assertEqual(http_client_factory.call_count, 2)
        for call in http_client_factory.call_args_list:
            self.assertEqual(call.kwargs["proxy"], proxy_url)
            self.assertIsInstance(call.kwargs["verify"], ssl.SSLContext)
            self.assertFalse(call.kwargs["trust_env"])
        self.assertEqual(
            requests_seen,
            [
                (
                    "GET",
                    "http://platform.invalid/v1/models",
                    "Bearer temporary-key",
                ),
                (
                    "POST",
                    "http://platform.invalid/v1/chat/completions",
                    "Bearer temporary-key",
                ),
            ],
        )
        self.assertEqual(client.models[0].base_url, baseurl)
        self.assertEqual(client.models[0].api_key_env, HARNESS_KEY_ENV)

    def test_startup_rejects_non_platform_model_baseurl(self) -> None:
        client = SimpleNamespace(
            models=(
                SimpleNamespace(base_url="https://third-party.example/v1"),
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch("tuneagent.harness.AgentEngine") as engine_cls:
                with self.assertRaisesRegex(RuntimeError, "base_url"):
                    run_harness_prompt(
                        baseurl="https://bench.example/v1",
                        key="secret",
                        prompt="问题",
                        workspace=tmp,
                        llm_client=client,  # type: ignore[arg-type]
                    )
        engine_cls.assert_not_called()

    def test_harness_budget_reserves_one_final_model_call(self) -> None:
        class BudgetLLM:
            def __init__(self) -> None:
                self.calls = 0
                self.tools_seen: list[list[dict[str, object]]] = []
                self.models = (
                    SimpleNamespace(
                        base_url="https://bench.example/v1",
                    ),
                )

            @property
            def current_model(self) -> SimpleNamespace:
                return SimpleNamespace(name="harness-bench")

            def has_any_api_key(self) -> bool:
                return True

            def complete(
                self,
                messages,
                tools,
                *,
                on_switch=None,
            ) -> LLMCompletion:
                del messages, on_switch
                self.calls += 1
                self.tools_seen.append(list(tools))
                if tools:
                    return LLMCompletion(
                        content="",
                        tool_calls=(
                            ToolCall(
                                id=f"list-{self.calls}",
                                name="list_files",
                                arguments_json='{"path":"."}',
                            ),
                        ),
                        model_name="harness-bench",
                    )
                return LLMCompletion(
                    content="最终答案",
                    tool_calls=(),
                    model_name="harness-bench",
                )

        llm = BudgetLLM()
        self.assertEqual(HARNESS_AGENT_LIMITS.max_tool_rounds, 12)
        self.assertEqual(HARNESS_AGENT_LIMITS.max_web_searches, 5)
        self.assertEqual(
            HARNESS_AGENT_LIMITS.max_web_searches_per_round,
            1,
        )
        self.assertEqual(HARNESS_AGENT_LIMITS.max_web_fetches, 10)
        self.assertEqual(HARNESS_AGENT_LIMITS.max_image_inspections, 1)
        self.assertTrue(HARNESS_AGENT_LIMITS.reserve_final_model_call)

        with tempfile.TemporaryDirectory() as tmp:
            result = run_harness_prompt(
                baseurl="https://bench.example/v1",
                key="secret",
                prompt="持续调用工具",
                workspace=tmp,
                llm_client=llm,  # type: ignore[arg-type]
            )

        self.assertIn("最终答案", result.answer)
        self.assertEqual(llm.calls, 12)
        self.assertEqual(len(llm.tools_seen), 12)
        self.assertTrue(all(llm.tools_seen[:11]))
        self.assertEqual(llm.tools_seen[-1], [])


if __name__ == "__main__":
    unittest.main()
