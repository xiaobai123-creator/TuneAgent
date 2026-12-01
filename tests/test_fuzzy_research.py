from __future__ import annotations

import unittest

from tuneagent.agent.engine import SYSTEM_PROMPT


class FuzzyResearchPromptTests(unittest.TestCase):
    def test_prompt_requests_structured_visible_plan(self) -> None:
        for marker in (
            "task_type",
            "候选理解",
            "拟搜索词",
            "wanted_artifact",
            "answer_condition",
            "不能直接",
            "网页版链接",
            "同音字",
            "常见说法",
            "尚未找到可核验的一手出处",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, SYSTEM_PROMPT)

    def test_prompt_does_not_hardcode_eval_answers(self) -> None:
        for answer in (
            "冰红茶",
            "科比",
            "孙宇晨",
            "滑动变祖器",
            "川普",
        ):
            with self.subTest(answer=answer):
                self.assertNotIn(answer, SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
