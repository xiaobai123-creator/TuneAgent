from __future__ import annotations

import unittest

from tuneagent.agent.grounding import (
    check_grounded,
    collect_tool_urls,
    extract_urls,
    valid_content_count_from_trace,
)


def _trace() -> list[dict]:
    return [
        {
            "type": "web_search",
            "step": 1,
            "result_urls": [
                "https://example.com/a",
                "https://example.com/b",
            ],
        },
        {
            "type": "web_fetch",
            "step": 2,
            "url": "https://example.com/a",
            "final_url": "https://example.com/final-a",
            "outcome": "success",
            "valid_content": True,
        },
        {
            "type": "stop",
            "step": 3,
            "valid_content_count": 1,
        },
    ]


class GroundingTests(unittest.TestCase):
    def test_extracts_markdown_angle_and_bare_urls(self) -> None:
        text = (
            "[官方](https://example.com/a)。 "
            "<https://example.com/b> "
            "以及 https://example.com/c）。"
        )

        self.assertEqual(
            extract_urls(text),
            (
                "https://example.com/a",
                "https://example.com/b",
                "https://example.com/c",
            ),
        )

    def test_strips_inline_code_ticks_from_bare_urls(self) -> None:
        self.assertEqual(
            extract_urls("见 `https://www.python.org/downloads/`。"),
            ("https://www.python.org/downloads",),
        )

    def test_stops_at_baseline_chinese_url_boundaries(self) -> None:
        text = (
            "https://www.python.org/downloads/release/python-3152/（以上内容来自正文）"
            " https://github.com/MoonshotAI/Kimi-K3`（README）"
            " https://github.com/zai-org/GLM-4.5、https://github.com/deepseek-ai"
            " “https://example.com/quote”"
        )

        self.assertEqual(
            extract_urls(text),
            (
                "https://www.python.org/downloads/release/python-3152",
                "https://github.com/MoonshotAI/Kimi-K3",
                "https://github.com/zai-org/GLM-4.5",
                "https://github.com/deepseek-ai",
                "https://example.com/quote",
            ),
        )

    def test_strips_markdown_emphasis_after_bare_url(self) -> None:
        self.assertEqual(
            extract_urls("**https://www.photopea.com/****"),
            ("https://www.photopea.com/",),
        )

    def test_markdown_url_keeps_balanced_parentheses_without_short_prefix(
        self,
    ) -> None:
        url = (
            "https://zh.wikipedia.org/wiki/"
            "%E5%93%88%E5%9F%BA%E7%B1%B3_(%E7%BD%91%E7%BB%9C%E7%94%A8%E8%AF%AD)"
        )
        self.assertEqual(
            extract_urls(f"[维基百科]({url})"),
            (url,),
        )
        self.assertEqual(
            extract_urls(f"来源：{url}；另见说明"),
            (url,),
        )

    def test_collects_search_fetch_user_and_previous_urls(self) -> None:
        urls = collect_tool_urls(
            _trace(),
            "请看 https://user.example/page",
            previous_urls=("https://prior.example/tool",),
        )

        self.assertIn("https://example.com/a", urls)
        self.assertIn("https://example.com/b", urls)
        self.assertIn("https://example.com/final-a", urls)
        self.assertIn("https://user.example/page", urls)
        self.assertIn("https://prior.example/tool", urls)

    def test_grounded_answer_has_no_violations(self) -> None:
        answer = (
            "结论来自[已读页面](https://example.com/final-a)。"
        )

        self.assertEqual(check_grounded(answer, _trace(), "问题"), ())

    def test_ungrounded_url_is_reported(self) -> None:
        violations = check_grounded(
            "参考 [伪造来源](https://evil.example/source)。",
            _trace(),
            "问题",
        )

        self.assertEqual(
            violations,
            ("ungrounded_url: https://evil.example/source",),
        )

    def test_trace_navigation_query_matches_bare_answer_url(self) -> None:
        trace = [
            {
                "type": "web_search",
                "step": 1,
                "result_urls": [
                    "https://baike.baidu.com/item/示例词条?"
                    "fromtitle=旧标题&fromid=123456&fromModule=lemma_inlink"
                ],
            },
            {
                "type": "stop",
                "step": 2,
                "valid_content_count": 0,
            },
        ]

        self.assertEqual(
            check_grounded(
                "参考 https://baike.baidu.com/item/示例词条",
                trace,
                "问题",
            ),
            (),
        )

    def test_trace_bare_url_matches_answer_with_navigation_query(self) -> None:
        trace = [
            {
                "type": "web_search",
                "step": 1,
                "result_urls": [
                    "https://baike.baidu.com/item/示例词条"
                ],
            },
            {
                "type": "stop",
                "step": 2,
                "valid_content_count": 0,
            },
        ]

        self.assertEqual(
            check_grounded(
                "参考 https://baike.baidu.com/item/示例词条?"
                "fromtitle=旧标题&fromid=123456&froms=page",
                trace,
                "问题",
            ),
            (),
        )

    def test_trace_page_links_and_scheme_variants_are_grounded(self) -> None:
        trace = [
            {
                "type": "web_fetch",
                "url": "http://example.com/article",
                "final_url": "http://example.com/article",
                "outcome": "success",
                "valid_content": True,
                "page_links": [
                    {
                        "url": (
                            "http://example.com/files/attachment.pdf"
                        ),
                        "text": "attachment",
                    },
                    {
                        "url": (
                            "https://api-docs.example/news/item"
                            "?trk=public_post-text"
                        ),
                        "text": "news",
                    },
                ],
            },
            {
                "type": "stop",
                "valid_content_count": 1,
            },
        ]
        answer = (
            "[正文](https://example.com/article) "
            "[附件](https://example.com/files/attachment.pdf) "
            "[新闻](https://api-docs.example/news/item)"
        )
        self.assertEqual(check_grounded(answer, trace, "问题"), ())

    def test_body_claim_without_valid_content_is_reported(self) -> None:
        trace = [
            {
                "type": "web_fetch",
                "step": 1,
                "outcome": "empty",
                "valid_content": False,
            },
            {
                "type": "stop",
                "step": 2,
                "valid_content_count": 0,
            },
        ]

        violations = check_grounded("我已阅读正文并确认。", trace, "问题")

        self.assertEqual(len(violations), 1)
        self.assertTrue(violations[0].startswith("unsupported_body_claim:"))
        self.assertEqual(valid_content_count_from_trace(trace), 0)

    def test_negated_body_claim_is_allowed(self) -> None:
        trace = [
            {
                "type": "stop",
                "step": 1,
                "valid_content_count": 0,
            }
        ]

        self.assertEqual(
            check_grounded("未读取正文，无法确认。", trace, "问题"),
            (),
        )
        self.assertEqual(
            check_grounded(
                "页面玩法没有从正文核实，仅能读到页面元数据。",
                trace,
                "问题",
            ),
            (),
        )

    def test_grounding_allows_successful_image_evidence_url(self) -> None:
        trace = [
            {
                "type": "inspect_image",
                "step": 1,
                "url": "https://example.com/chart.png",
                "final_url": "https://example.com/chart.png",
                "outcome": "success",
                "evidence_type": "visual",
            },
            {
                "type": "stop",
                "step": 2,
                "valid_content_count": 0,
                "visual_evidence_count": 1,
            },
        ]

        self.assertEqual(
            check_grounded(
                "图中文字为 VISION-7391。"
                "来源：https://example.com/chart.png",
                trace,
                "读取这张图片",
            ),
            (),
        )
        self.assertEqual(valid_content_count_from_trace(trace), 0)


if __name__ == "__main__":
    unittest.main()
