from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from analyze_harness_run import discover_traces  # noqa: E402

from tuneagent.harness import (  # noqa: E402
    HARNESS_RUN_GAP_SECONDS,
    _harness_trace_path,
    _prune_old_harness_runs,
    _resolve_harness_run_dir,
    _write_harness_trace,
)


def _messages(final_answer: str, prompt: str = "题目") -> list[dict[str, str]]:
    return [
        {"role": "system", "content": "system"},
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": final_answer},
    ]


class HarnessRunDirTests(unittest.TestCase):
    def test_resolve_reuses_fresh_run_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            run_a = runs / "run_20261222_100000"
            run_a.mkdir(parents=True)
            now = time.time()
            os.utime(run_a, (now, now - 60))

            resolved = _resolve_harness_run_dir(runs_dir=runs, now=now)

        self.assertEqual(resolved, run_a)

    def test_resolve_creates_new_dir_after_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            run_old = runs / "run_20261201_000000"
            run_old.mkdir(parents=True)
            now = time.time()
            os.utime(run_old, (now, now - HARNESS_RUN_GAP_SECONDS - 10))

            resolved = _resolve_harness_run_dir(runs_dir=runs, now=now)

        self.assertNotEqual(resolved, run_old)
        self.assertTrue(resolved.name.startswith("run_"))
        self.assertEqual(resolved.parent, runs)

    def test_resolve_ignores_non_run_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            stray = runs / "stray"
            stray.mkdir(parents=True)

            resolved = _resolve_harness_run_dir(runs_dir=runs)

        self.assertNotEqual(resolved, stray)
        self.assertTrue(resolved.name.startswith("run_"))


class HarnessTracePathTests(unittest.TestCase):
    def test_trace_path_unique_per_prompt(self) -> None:
        run_dir = Path("/tmp/run_x")

        first = _harness_trace_path("题目甲", run_dir, now=1730000000.0)
        same = _harness_trace_path("题目甲", run_dir, now=1730000000.0)
        other = _harness_trace_path("题目乙", run_dir, now=1730000000.0)

        self.assertEqual(first.parent, run_dir)
        self.assertEqual(first.suffix, ".jsonl")
        self.assertEqual(first, same)
        self.assertNotEqual(first, other)


class HarnessPruneTests(unittest.TestCase):
    def test_prune_keeps_recent_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            runs.mkdir()
            now = time.time()
            for index in range(5):
                run = runs / f"run_{index}"
                run.mkdir()
                os.utime(run, (now, now - index * 1000))

            _prune_old_harness_runs(runs_dir=runs, max_dirs=3)

            remaining = sorted(entry.name for entry in runs.iterdir())
        self.assertEqual(remaining, ["run_0", "run_1", "run_2"])

    def test_prune_noop_when_within_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            runs.mkdir()
            for index in range(2):
                (runs / f"run_{index}").mkdir()

            _prune_old_harness_runs(runs_dir=runs, max_dirs=3)

            remaining = sorted(entry.name for entry in runs.iterdir())
        self.assertEqual(remaining, ["run_0", "run_1"])


class HarnessWriteTraceTests(unittest.TestCase):
    def test_consecutive_tasks_do_not_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            workspace = Path(tmp) / "ws"
            workspace.mkdir()

            first = _write_harness_trace(
                _messages("答案一"), "题目一", workspace, runs_dir=runs
            )
            second = _write_harness_trace(
                _messages("答案二"), "题目二", workspace, runs_dir=runs
            )

            self.assertNotEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
            self.assertEqual(first.parent, second.parent)
            self.assertTrue(first.parent.name.startswith("run_"))
            self.assertTrue(first.parent.is_relative_to(runs))

    def test_write_contains_prompt_and_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            workspace = Path(tmp) / "ws"
            workspace.mkdir()

            path = _write_harness_trace(
                _messages("最终答案", "题目正文"), "题目正文", workspace, runs_dir=runs
            )

            records = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            contents = " ".join(
                str(record.get("content") or "") for record in records
            )
            self.assertIn("题目正文", contents)
            self.assertIn("最终答案", contents)

    def test_write_falls_back_to_legacy_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "not_a_dir"
            runs.write_text("file", encoding="utf-8")
            workspace = Path(tmp) / "ws"
            workspace.mkdir()

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                path = _write_harness_trace(
                    _messages("答案"), "题目", workspace, runs_dir=runs
                )
            self.assertEqual(
                path,
                (workspace / ".harness-bench" / "trace.jsonl").resolve(),
            )
            self.assertTrue(path.is_file())
            self.assertIn("回退", stderr.getvalue())


class HarnessDiscoverTests(unittest.TestCase):
    def test_discover_finds_new_per_task_traces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_trace = (
                root
                / "data"
                / "harness_runs"
                / "run_20261222_170101"
                / "20261222_170101_ab12cd34.jsonl"
            )
            new_trace.parent.mkdir(parents=True)
            new_trace.write_text(
                json.dumps({"role": "user", "content": "新题"}) + "\n",
                encoding="utf-8",
            )
            legacy = root / "task" / ".harness-bench" / "trace.jsonl"
            legacy.parent.mkdir(parents=True)
            legacy.write_text(
                json.dumps({"role": "user", "content": "旧题"}) + "\n",
                encoding="utf-8",
            )
            unrelated = root / "data" / "traces" / "recent_turns.jsonl"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_text(
                json.dumps({"question": "无关"}) + "\n",
                encoding="utf-8",
            )

            traces, warnings = discover_traces([root])

        self.assertEqual(
            set(traces),
            {new_trace.resolve(), legacy.resolve()},
        )
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
