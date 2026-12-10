from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from analyze_harness_run import (  # noqa: E402
    analyze_trace,
    discover_traces,
    main,
    render_markdown,
)


def _record(**values: object) -> dict[str, object]:
    return dict(values)


def _write_trace(path: Path, records: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in records
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _normal_records() -> list[dict[str, object]]:
    return [
        _record(role="system", content="不得展示"),
        _record(role="user", content="APEC 期间的美食是什么？"),
        _record(
            role="assistant",
            content="",
            tool_calls=[{"id": "search-1"}],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        ),
        _record(
            role="tool",
            name="web_search",
            arguments={"query": "APEC 美食"},
            result={
                "ok": True,
                "query": "APEC 美食",
                "results": [
                    {"url": "https://example.com/a"},
                    {"url": "https://example.com/b"},
                    {"url": "https://example.com/a"},
                ],
                "provider_status": {
                    "Tavily": {"status": "success", "count": 2},
                    "DeepSeek": {"status": "empty", "count": 0},
                    "Bing": {"status": "error", "count": 0, "error_type": "timeout"},
                },
            },
        ),
        _record(
            role="assistant",
            content="",
            tool_calls=[{"id": "fetch-1"}],
            usage={"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
        ),
        _record(
            role="tool",
            name="web_fetch",
            arguments={"url": "https://example.com/a?token=secret"},
            result={
                "outcome": "success",
                "final_url": "https://example.com/a?token=secret",
                "title": "页面 A",
                "content_chars": 1200,
                "renderer": "static",
                "assets": [],
            },
        ),
        _record(
            role="assistant",
            content="答案来源：https://example.com/a。这里还有更多解释。",
            usage={"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340},
        ),
    ]


class AnalyzeHarnessRunTests(unittest.TestCase):
    def test_analyzes_search_fetch_answer_usage_and_evidence_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = _write_trace(
                Path(tmp) / "task-a" / ".harness-bench" / "trace.jsonl",
                _normal_records(),
            )
            analysis = analyze_trace(trace)
            report = render_markdown([analysis])

        self.assertEqual(analysis.user_prompt, "APEC 期间的美食是什么？")
        self.assertEqual([step.query for step in analysis.searches], ["APEC 美食"])
        self.assertEqual(len(analysis.searched_urls), 2)
        self.assertEqual(len(analysis.fetched_success_urls), 1)
        self.assertEqual(len(analysis.cited_urls), 1)
        self.assertEqual(analysis.evidence_chain, (2, 1, 1))
        self.assertEqual(analysis.total_tokens, 690)
        self.assertEqual(analysis.suspicious_flags, ())
        self.assertNotIn("不得展示", report)
        self.assertIn("2 个搜索 URL → 1 个成功抓取 URL → 1 个回答引用 URL", report)
        self.assertIn("Tavily:success(2)", report)
        self.assertIn("token=%5BREDACTED%5D", report)
        self.assertNotIn("secret", report)

    def test_marks_suspicious_features_and_keeps_malformed_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad-task" / ".harness-bench" / "trace.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    _record(role="user", content="查资料"),
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    _record(
                        role="tool",
                        name="web_search",
                        arguments={"query": "失败查询"},
                        result={
                            "ok": True,
                            "provider_status": {
                                "Tavily": {"status": "error", "count": 0},
                                "DeepSeek": {"status": "error", "count": 0},
                            },
                        },
                    ),
                    ensure_ascii=False,
                )
                + "\n"
                + "{broken json\n",
                encoding="utf-8",
            )
            analysis = analyze_trace(path)
            report = render_markdown([analysis])

        self.assertEqual(
            analysis.suspicious_flags,
            (
                "zero_fetch",
                "all_providers_failed",
                "empty_answer",
                "platform_model_not_called",
            ),
        )
        self.assertIn("trace 未记录 token 用量", analysis.data_warnings)
        self.assertTrue(
            any(
                warning.startswith("第 3 行不是有效 JSON")
                for warning in analysis.data_warnings
            )
        )
        self.assertIn("未记录", report)

    def test_discovery_is_recursive_and_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = _write_trace(
                root / "run" / "one" / ".harness-bench" / "trace.jsonl",
                [_record(role="user", content="一")],
            )
            second = _write_trace(
                root / "run" / "two" / ".harness-bench" / "trace.jsonl",
                [_record(role="user", content="二")],
            )

            traces, warnings = discover_traces([root, first])

        self.assertEqual(traces, [first.resolve(), second.resolve()])
        self.assertEqual(warnings, [])

    def test_cli_writes_report_and_refuses_to_overwrite_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = _write_trace(
                Path(tmp) / "task" / ".harness-bench" / "trace.jsonl",
                [_record(role="user", content="问题")],
            )
            output = Path(tmp) / "report.md"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([str(trace.parent.parent), "--output", str(output)])

            self.assertEqual(code, 0)
            self.assertTrue(output.is_file())
            self.assertIn("Harness Bench 轨迹分析", output.read_text(encoding="utf-8"))
            self.assertEqual(stdout.getvalue().strip(), str(output.resolve()))
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(
                    main([str(trace), "--output", str(trace)]),
                    2,
                )
            self.assertIn("不能覆盖输入", stderr.getvalue())

    def test_answer_preview_stops_at_two_hundred_characters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            answer = "甲" * 199 + "乙" * 20
            trace = _write_trace(
                Path(tmp) / "long-answer" / ".harness-bench" / "trace.jsonl",
                [
                    _record(role="user", content="长回答"),
                    _record(role="assistant", content=answer),
                ],
            )
            report = render_markdown([analyze_trace(trace)])

        self.assertIn("甲" * 199 + "乙", report)
        self.assertNotIn("甲" * 199 + "乙" * 2, report)


if __name__ == "__main__":
    unittest.main()
