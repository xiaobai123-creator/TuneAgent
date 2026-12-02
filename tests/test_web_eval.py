from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_web_eval import (  # noqa: E402
    DEFAULT_DATASET,
    LOCKED_MODEL_ID,
    load_dataset,
    recheck_grounding_results,
    summarize_results,
)


class WebEvalDatasetTests(unittest.TestCase):
    def test_locked_set_has_thirty_cases_and_exact_control_group(self) -> None:
        dataset = load_dataset(DEFAULT_DATASET)
        cases = dataset["cases"]

        self.assertEqual(dataset["status"], "locked")
        self.assertEqual(len(cases), 30)
        self.assertEqual(
            {
                case["id"]
                for case in cases
                if case.get("is_control") is True
            },
            {
                "python-latest-stable",
                "python-release-3152",
                "moe-2025-major-approval",
                "python-download-page",
                "link-photopea-web",
            },
        )
        self.assertEqual(
            {case["category"] for case in cases},
            {
                "official_fact",
                "latest_event",
                "meme_origin",
                "ambiguous_link",
                "image_gif",
                "edge_evidence",
            },
        )

    def test_every_case_has_required_schema(self) -> None:
        for case in load_dataset(DEFAULT_DATASET)["cases"]:
            with self.subTest(case=case["id"]):
                for field in (
                    "id",
                    "category",
                    "question",
                    "expected",
                    "required_evidence",
                    "requires_fetch",
                    "must_trigger_gate",
                    "artifact_type",
                    "is_control",
                ):
                    self.assertIn(field, case)


class WebEvalSummaryTests(unittest.TestCase):
    def test_grounding_recheck_uses_current_parser(self) -> None:
        result = {
            "case_id": "url",
            "question": "读取页面",
            "final_answer": "来源：https://example.com/a（说明）",
            "research_trace": [
                {
                    "type": "web_search",
                    "result_urls": ["https://example.com/a"],
                },
                {
                    "type": "stop",
                    "valid_content_count": 1,
                },
            ],
            "valid_content_count": 1,
            "grounding_violations": ["stale"],
        }

        refreshed = recheck_grounding_results([result])

        self.assertEqual(refreshed[0]["grounding_violations"], [])

    def test_manual_scores_control_and_media_metrics(self) -> None:
        results = [
            {
                "case_id": "control",
                "category": "official_fact",
                "is_control": True,
                "requires_fetch": True,
                "artifact_type": "text",
                "status": "ok",
                "valid_content_count": 1,
                "provider_coverage": 2,
                "grounding_violations": [],
                "gate_defied": False,
                "asset_urls": [],
            },
            {
                "case_id": "gif",
                "category": "image_gif",
                "is_control": False,
                "requires_fetch": True,
                "artifact_type": "image_gif",
                "status": "ok",
                "valid_content_count": 0,
                "provider_coverage": 1,
                "grounding_violations": ["ungrounded_url: x"],
                "gate_defied": True,
                "asset_urls": ["https://example.com/a.gif"],
            },
        ]
        manual = {
            "control": {
                "correctness": 2,
                "evidence": 2,
                "citation": 2,
            },
            "gif": {
                "correctness": 1,
                "evidence": 1,
                "citation": 2,
            },
        }

        summary = summarize_results(results, manual)

        self.assertEqual(summary["model"], LOCKED_MODEL_ID)
        self.assertEqual(
            summary["groups"]["control"]["manual_average"],
            6.0,
        )
        self.assertEqual(
            summary["groups"]["image_gif"]["media_candidate_rate"],
            1.0,
        )
        self.assertEqual(
            summary["groups"]["image_gif"]["valid_fetch_rate"],
            0.0,
        )


if __name__ == "__main__":
    unittest.main()
