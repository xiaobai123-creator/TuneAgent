from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tuneagent.harness import (
    HarnessTaskResult,
    HarnessToolExecutor,
    build_trace,
    main,
    parse_args,
    run_harness_prompt,
)
from tuneagent.agent.events import AgentEvent, AgentTurnResult, EventKind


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
                        llm_client=object(),  # type: ignore[arg-type]
                    )


if __name__ == "__main__":
    unittest.main()
