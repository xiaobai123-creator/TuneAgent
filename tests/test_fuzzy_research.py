from __future__ import annotations

import unittest

from tuneagent.agent.playbook_registry import (
    build_system_prompt,
    load_playbook,
)


class FuzzyResearchPromptTests(unittest.TestCase):
    def test_prompt_requests_structured_visible_plan(self) -> None:
        prompt, active = build_system_prompt(
            "请帮我查一个网络热梗的出处和原视频，可能有谐音或错别字"
        )
        self.assertIn("ambiguity_planning", active)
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
                self.assertIn(marker, prompt)

    def test_prompt_does_not_hardcode_eval_answers(self) -> None:
        prompt, _ = build_system_prompt(
            "请帮我查一个网络热梗的出处和原视频，可能有谐音或错别字"
        )
        for answer in (
            "冰红茶",
            "科比",
            "孙宇晨",
            "滑动变祖器",
            "川普",
        ):
            with self.subTest(answer=answer):
                self.assertNotIn(answer, prompt)
                self.assertNotIn(answer, load_playbook("ambiguity_planning").content)


if __name__ == "__main__":
    unittest.main()
