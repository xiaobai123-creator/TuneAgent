from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.llm_client import LLMCompletion
from tuneagent.agent.playbook_registry import (
    PLAYBOOK_DIR,
    base_system_prompt,
    build_system_prompt,
    detect_task_modes,
    load_playbook,
    select_playbooks,
)
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.agent.web_intent import detect_image_intent, detect_web_intent

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _NoToolLLM:
    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="fake")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None) -> LLMCompletion:
        del messages, tools, on_switch
        return LLMCompletion(
            content="已基于现有信息完成。",
            tool_calls=(),
            model_name="fake",
        )


class PlaybookSelectionTests(unittest.TestCase):
    def test_base_prompt_is_short_and_generic(self) -> None:
        base = base_system_prompt()
        self.assertLess(len(base), 1600)
        for forbidden in (
            "锦鲤",
            "橙捏",
            "Frusty",
            "epoch 1",
            "zhihu.com",
            "m.weibo.cn",
            "douyin.com",
            "updates.php",
            "voteups",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, base)

    def test_all_playbooks_are_generic_and_contain_no_benchmark_answers(self) -> None:
        files = sorted(PLAYBOOK_DIR.glob("*.md"))
        self.assertGreaterEqual(len(files), 7)
        combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
        for forbidden in (
            "锦鲤",
            "橙捏",
            "Frusty",
            "Flustty",
            "epoch 1",
            "zhihu.com",
            "m.weibo.cn",
            "douyin.com",
            "updates.php",
            "voteups",
            "vidIQ",
            "四川省成都市",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, combined)

    def test_counting_task_selects_research_and_counting_playbooks(self) -> None:
        prompt, active = build_system_prompt(
            "请统计某栏目在 2024 年 8 月至 9 月期间发布的公告数量"
        )
        self.assertEqual(active, ("web_research", "counting_lists"))
        self.assertIn("列表、分页与时段统计通用方法", prompt)
        self.assertNotIn("视觉证据读取通用方法", prompt)

    def test_visual_task_selects_visual_playbook(self) -> None:
        text = "请查看这张截图里的折线图并读取数据"
        prompt, active = build_system_prompt(
            text,
            image_intent=detect_image_intent(text),
            web_intent=detect_web_intent(text),
        )
        self.assertEqual(active, ("web_research", "visual_evidence"))
        self.assertIn("不能只返回图例和坐标轴", prompt)

    def test_ranking_task_selects_entity_ranking_playbook(self) -> None:
        prompt, active = build_system_prompt(
            "某榜单中排名第一的粉丝昵称是什么？"
        )
        self.assertEqual(active, ("web_research", "entity_ranking"))
        self.assertIn("排序列表", prompt)

    def test_history_task_selects_history_playbook(self) -> None:
        prompt, active = build_system_prompt(
            "请查明这条记录的更新日期，并原样抄录该行的 Source 字段"
        )
        self.assertEqual(active, ("web_research", "history_changes"))
        self.assertIn("更新日志", prompt)

    def test_fuzzy_task_selects_ambiguity_playbook(self) -> None:
        prompt, active = build_system_prompt(
            "这个网络热梗的出处和原视频是什么？可能是错别字"
        )
        self.assertEqual(active, ("web_research", "ambiguity_planning"))
        self.assertIn("候选理解", prompt)

    def test_music_only_task_does_not_load_web_playbooks(self) -> None:
        prompt, active = build_system_prompt("帮我搜索一些国风歌曲，按热度排序")
        self.assertEqual(active, ())
        self.assertIn("search_music", prompt)
        self.assertNotIn("联网资料检索通用方法", prompt)

    def test_selection_is_bounded(self) -> None:
        text = (
            "请查看这张图片中的榜单，统计 2024 年 8 月到 9 月每天更新的条目数量，"
            "并查明更新日志的 Source 字段和网络热梗出处"
        )
        playbooks = select_playbooks(
            text,
            image_intent=True,
            web_intent=detect_web_intent(text),
        )
        self.assertLessEqual(len(playbooks), 2)
        modes = detect_task_modes(text, image_intent=True)
        self.assertGreater(len(modes), 2)
        prompt, active = build_system_prompt(text, image_intent=True)
        self.assertEqual(len(active), 2)
        self.assertTrue(prompt.strip())

    def test_counting_playbook_has_page_bracketing_guidance(self) -> None:
        content = load_playbook("counting_lists").content
        self.assertIn("不要从第 1 页开始", content)
        self.assertIn("远距离探测页", content)
        self.assertIn("目标页码", content)
        self.assertIn("每一页仍计入抓取预算", content)

    def test_ambiguity_playbook_has_core_alias_guidance(self) -> None:
        content = load_playbook("ambiguity_planning").content
        self.assertIn("核心别名", content)
        self.assertIn("emoji", content)
        self.assertIn("去掉地点", content)

    def test_each_playbook_loads_from_packaged_markdown(self) -> None:
        for path in sorted(PLAYBOOK_DIR.glob("*.md")):
            playbook = load_playbook(path.stem)
            self.assertTrue(playbook.content.strip())
            self.assertEqual(playbook.playbook_id, path.stem)


class EnginePlaybookTests(unittest.TestCase):
    def test_engine_uses_turn_specific_playbooks_and_records_them(self) -> None:
        engine = AgentEngine(
            _NoToolLLM(),
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        result = engine.run_turn(
            "请统计某栏目在 2024 年 8 月至 9 月期间发布的公告数量"
        )
        self.assertEqual(
            result.active_playbooks,
            ("web_research", "counting_lists"),
        )
        self.assertIn("列表、分页与时段统计通用方法", engine.messages[0]["content"])
        self.assertNotIn("视觉证据读取通用方法", engine.messages[0]["content"])

        second = engine.run_turn("帮我搜索一些国风歌曲，按热度排序")
        self.assertEqual(second.active_playbooks, ())
        self.assertNotIn("列表、分页与时段统计通用方法", engine.messages[0]["content"])

    def test_reset_conversation_returns_to_base_prompt(self) -> None:
        engine = AgentEngine(
            _NoToolLLM(),
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        engine.run_turn("某榜单中排名第一的粉丝昵称是什么？")
        self.assertIn("排序列表", engine.messages[0]["content"])
        engine.reset_conversation()
        self.assertEqual(engine.messages[0]["content"], base_system_prompt())
        self.assertEqual(engine.active_playbooks, ())


if __name__ == "__main__":
    unittest.main()
