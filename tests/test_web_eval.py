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
    summarize_results,
)


class WebEvalDatasetTests(unittest.TestCase):
    def test_draft_has_thirty_cases_and_control_group(self) -> None:
        dataset = load_dataset(DEFAULT_DATASET)
        cases = dataset["cases"]

        self.assertEqual(dataset["status"], "draft_for_user_review")
        self.assertEqual(len(cases), 30)
        self.assertGreaterEqual(
            sum(bool(case.get("is_control")) for case in cases),
            5,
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
