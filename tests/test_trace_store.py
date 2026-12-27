from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tuneagent.agent.trace_store import (
    MAX_FINAL_ANSWER_CHARS,
    MAX_QUESTION_CHARS,
    append_trace_turn,
    load_trace_turns,
)


class TraceStoreTests(unittest.TestCase):
    def test_keeps_only_latest_twenty_five_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces" / "recent_turns.jsonl"
            for index in range(1, 29):
                saved = append_trace_turn(
                    f"question {index}",
                    f"answer {index}",
                    [
                        {
                            "type": "web_search",
                            "step": 1,
                            "query": f"q{index}",
                        }
                    ],
                    path=path,
                )
                self.assertEqual(saved, path)

            entries = load_trace_turns(path)
            self.assertEqual(len(entries), 25)
            self.assertEqual(
                [entry["question"] for entry in entries],
                [f"question {index}" for index in range(4, 29)],
            )
            self.assertEqual(entries[-1]["final_answer"], "answer 28")
            self.assertIn("timestamp", entries[-1])
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 25)
            for line in lines:
                json.loads(line)

    def test_corrupt_existing_lines_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent_turns.jsonl"
            valid = json.dumps(
                {
                    "timestamp": "2026-12-21T00:00:00+00:00",
                    "question": "old",
                    "final_answer": "old answer",
                    "research_trace": [{"type": "web_search"}],
                },
                ensure_ascii=False,
            )
            path.write_text(
                "not json\n"
                + json.dumps([1, 2, 3])
                + "\n"
                + valid
                + "\n{broken\n",
                encoding="utf-8",
            )

            append_trace_turn(
                "new",
                "new answer",
                [{"type": "web_fetch"}],
                path=path,
            )

            entries = load_trace_turns(path)
            self.assertEqual(
                [entry["question"] for entry in entries],
                ["old", "new"],
            )

    def test_redacts_secrets_and_cookies_in_all_fields(self) -> None:
        secrets = {
            "FIRECRAWL_API_KEY": "fc-SECRET-FIRECRAWL-123",
            "DEEPSEEK_API_KEY": "sk-deepseek-SECRET-456",
            "TUNEAGENT_HARNESS_TEMP_KEY": "HARNESS-TEMP-SECRET-789",
            "WEIBO_COOKIE": (
                "SUB=weibo-cookie-secret-111; "
                "SUBP=weibo-subp-secret-222"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent_turns.jsonl"
            with patch.dict(os.environ, secrets, clear=True):
                append_trace_turn(
                    "problem fc-SECRET-FIRECRAWL-123 sk-deepseek-SECRET-456",
                    (
                        "answer weibo-cookie-secret-111 "
                        "HARNESS-TEMP-SECRET-789"
                    ),
                    [
                        {
                            "type": "web_fetch",
                            "url": "https://user:proxy-pass@example.com/a",
                            "error": (
                                "Authorization: Bearer fc-SECRET-FIRECRAWL-123; "
                                "SUB=weibo-cookie-secret-111; "
                                "token=HARNESS-TEMP-SECRET-789"
                            ),
                            "nested": {
                                "value": "weibo-subp-secret-222"
                            },
                        }
                    ],
                    path=path,
                )
            raw = path.read_text(encoding="utf-8")
            entries = load_trace_turns(path)
            entry = entries[0]

        for secret in (
            "fc-SECRET-FIRECRAWL-123",
            "sk-deepseek-SECRET-456",
            "HARNESS-TEMP-SECRET-789",
            "weibo-cookie-secret-111",
            "weibo-subp-secret-222",
            "proxy-pass",
        ):
            self.assertNotIn(secret, raw)
            self.assertNotIn(secret, json.dumps(entry, ensure_ascii=False))
        self.assertIn("[REDACTED]", entry["question"])
        self.assertIn("[REDACTED]", entry["final_answer"])
        self.assertIn(
            "[REDACTED]",
            entry["research_trace"][0]["error"],
        )
        self.assertIn(
            "[REDACTED]",
            entry["research_trace"][0]["url"],
        )

    def test_truncates_question_and_final_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent_turns.jsonl"
            append_trace_turn(
                "q" * (MAX_QUESTION_CHARS + 500),
                "a" * (MAX_FINAL_ANSWER_CHARS + 500),
                [{"type": "web_search", "query": "kept"}],
                path=path,
            )
            entry = load_trace_turns(path)[0]

        self.assertEqual(len(entry["question"]), MAX_QUESTION_CHARS)
        self.assertTrue(entry["question"].endswith("…"))
        self.assertEqual(len(entry["final_answer"]), MAX_FINAL_ANSWER_CHARS)
        self.assertTrue(entry["final_answer"].endswith("…"))
        self.assertEqual(
            entry["research_trace"],
            [{"type": "web_search", "query": "kept"}],
        )

    def test_empty_or_missing_trace_is_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent_turns.jsonl"
            self.assertIsNone(
                append_trace_turn("q", "a", None, path=path)
            )
            self.assertIsNone(
                append_trace_turn("q", "a", [], path=path)
            )
            self.assertIsNone(
                append_trace_turn("q", "a", (), path=path)
            )
            self.assertFalse(path.exists())
            self.assertEqual(load_trace_turns(path), [])

    def test_atomic_replace_failure_cleans_temp_and_preserves_file(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "recent_turns.jsonl"
            append_trace_turn(
                "old",
                "old answer",
                [{"type": "web_search"}],
                path=path,
            )
            previous = path.read_text(encoding="utf-8")

            with patch(
                "tuneagent.agent.trace_store.os.replace",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    append_trace_turn(
                        "new",
                        "new answer",
                        [{"type": "web_fetch"}],
                        path=path,
                    )

            self.assertEqual(path.read_text(encoding="utf-8"), previous)
            leftovers = [
                item.name
                for item in folder.iterdir()
                if item.name != path.name
            ]
            self.assertEqual(leftovers, [])

    def test_generator_trace_is_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent_turns.jsonl"
            saved = append_trace_turn(
                "q",
                "a",
                (
                    {"type": "web_search", "step": index}
                    for index in (1, 2)
                ),
                path=path,
            )
            entries = load_trace_turns(path)

        self.assertEqual(saved, path)
        self.assertEqual(
            entries[0]["research_trace"],
            [
                {"type": "web_search", "step": 1},
                {"type": "web_search", "step": 2},
            ],
        )


if __name__ == "__main__":
    unittest.main()
