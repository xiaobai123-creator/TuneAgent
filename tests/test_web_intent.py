from __future__ import annotations

import unittest

from tuneagent.agent.web_intent import (
    detect_image_intent,
    detect_web_intent,
    detect_web_required,
    extract_user_urls,
)


class WebIntentTests(unittest.TestCase):
    def test_current_meme_and_media_requests_require_web(self) -> None:
        queries = (
            "最近一次 DeepSeek 发布是什么",
            "大学生常说的大结果这个说法的溯源",
            "奶娃闪身步 gif 图片链接",
            "滑动变祖器网页版链接",
            "APEC 期间川普赞美的带帽子美食",
        )
        for query in queries:
            with self.subTest(query=query):
                self.assertTrue(detect_web_required(query))

    def test_explicit_url_requests_direct_fetch(self) -> None:
        intent = detect_web_intent(
            "读取 https://www.python.org/downloads/ 页面。"
        )

        self.assertTrue(intent.required)
        self.assertTrue(intent.prefer_fetch)
        self.assertIn("explicit_url", intent.categories)
        self.assertEqual(
            extract_user_urls("看 https://example.com/a。"),
            ("https://example.com/a",),
        )

    def test_music_download_and_clear_chat_do_not_require_web(self) -> None:
        for text in (
            "国风 按热度 前15",
            "下载 12345",
            "你好",
            "谢谢！",
            "帮我找几首周杰伦的歌",
        ):
            with self.subTest(text=text):
                self.assertFalse(detect_web_required(text))

    def test_empty_input_is_not_web_intent(self) -> None:
        self.assertFalse(detect_web_required("   "))
        self.assertEqual(detect_web_intent("").matched_terms, ())

    def test_detects_explicit_image_and_chart_intent(self) -> None:
        for text in (
            "请读取这张榜单截图中的数字",
            "对比这张曲线图的整数点",
            "这张头像里的文字是什么",
            "请查看 https://example.com/chart.png 的内容",
            "read the screenshot",
        ):
            with self.subTest(text=text):
                self.assertTrue(detect_image_intent(text))

    def test_plain_text_queries_do_not_request_image_evidence(self) -> None:
        for text in (
            "Python 最新稳定版是多少",
            "查一下这个公开公告的发布日期",
            "请检索网页资料并读取正文",
            "Summarize this paragraph",
        ):
            with self.subTest(text=text):
                self.assertFalse(detect_image_intent(text))


if __name__ == "__main__":
    unittest.main()
