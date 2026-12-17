from __future__ import annotations

import unittest

from tuneagent.agent.session_view import (
    SessionState,
    answer_preview,
    compact_step_line,
    has_web_research,
    trace_lines,
    trace_markdown,
    trace_summary,
)


def _trace(*, valid_count: int = 1) -> list[dict]:
    return [
        {
            "type": "web_search",
            "step": 1,
            "query": "滑动变祖器 网页版 链接",
            "provider_status": {
                "tavily": {"status": "success", "count": 2},
                "deepseek": {"status": "success", "count": 1},
                "bing": {"status": "success", "count": 1},
            },
            "elapsed_ms": 2000,
            "reason": "候选理解：可能是某个梗，不应展示",
        },
        {
            "type": "web_fetch",
            "step": 2,
            "title": "示例页面",
            "url": "https://example.com/article",
            "final_url": "https://example.com/article",
            "outcome": "success" if valid_count else "empty",
            "valid_content": bool(valid_count),
            "content_chars": 1200 if valid_count else 0,
            "elapsed_ms": 4000,
            "content": "完整正文不得出现在轨迹里",
        },
        {
            "type": "web_fetch",
            "step": 3,
            "title": "空页面",
            "url": "https://example.com/empty",
            "outcome": "empty",
            "valid_content": False,
            "content_chars": 0,
            "elapsed_ms": 1000,
        },
        {
            "type": "stop",
            "step": 4,
            "message": "已获得 1 篇有效正文，模型结束检索并整理回答",
            "search_calls": 1,
            "fetch_calls": 2,
            "valid_content_count": valid_count,
            "elapsed_ms": 5000,
        },
    ]


class TraceViewTests(unittest.TestCase):
    def test_summary_uses_stop_elapsed_and_state_valid_count(self) -> None:
        summary = trace_summary(_trace(valid_count=1))

        self.assertIn("阅读 1 篇正文", summary)
        self.assertIn("5 秒", summary)
        self.assertNotIn("7 秒", summary)
        self.assertIn("/trace", summary)

    def test_summary_reports_no_valid_body(self) -> None:
        summary = trace_summary(_trace(valid_count=0))

        self.assertIn("未获得有效正文", summary)
        self.assertNotIn("阅读 0 篇正文", summary)
        self.assertIn("/trace", summary)

    def test_summary_and_trace_render_visual_evidence(self) -> None:
        trace = [
            {
                "type": "inspect_image",
                "step": 1,
                "url": "https://example.com/chart.png",
                "final_url": "https://example.com/chart.png",
                "outcome": "success",
                "confidence": 0.93,
                "evidence_type": "visual",
            },
            {
                "type": "stop",
                "step": 2,
                "valid_content_count": 0,
                "visual_evidence_count": 1,
                "elapsed_ms": 1000,
            },
        ]

        summary = trace_summary(trace)
        compact = compact_step_line(trace[0])
        rendered = "\n".join(trace_lines(trace))

        self.assertIn("理解 1 张图片", summary)
        self.assertIn("理解图片", compact)
        self.assertIn("置信度 0.93", rendered)
        self.assertIn("https://example.com/chart.png", rendered)

    def test_summary_is_empty_without_web_steps(self) -> None:
        self.assertEqual(trace_summary([]), "")
        self.assertFalse(has_web_research([]))

    def test_compact_search_status_uses_existing_trace_fields(self) -> None:
        partial = {
            "type": "web_search",
            "step": 1,
            "query": "测试",
            "deduped_count": 1,
            "new_unique_urls": 0,
            "provider_status": {
                "tavily": {
                    "status": "success",
                    "count": 1,
                    "error_type": "",
                },
                "bing": {
                    "status": "empty",
                    "count": 0,
                    "error_type": "",
                },
            },
            "diagnostics": {"error": ""},
            "elapsed_ms": 1234,
            "reason": "不应显示",
        }
        no_result = {
            "type": "web_search",
            "step": 2,
            "query": "无结果",
            "deduped_count": 0,
            "new_unique_urls": 0,
            "provider_status": {
                "tavily": {
                    "status": "empty",
                    "count": 0,
                    "error_type": "",
                }
            },
            "diagnostics": {"error": ""},
        }
        failed = {
            **no_result,
            "step": 3,
            "provider_status": {
                "tavily": {
                    "status": "error",
                    "count": 0,
                    "error_type": "network",
                }
            },
            "diagnostics": {"error": "network failure"},
        }
        timeout = {
            **no_result,
            "step": 4,
            "provider_status": {
                "tavily": {
                    "status": "error",
                    "count": 0,
                    "error_type": "timeout",
                },
                "deepseek": {
                    "status": "error",
                    "count": 0,
                    "error_type": "timeout",
                },
            },
            "diagnostics": {"error": "timeout"},
        }

        self.assertEqual(compact_step_line(partial), "[1] 搜索 “测试” · 成功")
        self.assertEqual(compact_step_line(no_result), "[2] 搜索 “无结果” · 无结果")
        self.assertEqual(compact_step_line(failed), "[3] 搜索 “无结果” · 失败")
        self.assertEqual(compact_step_line(timeout), "[4] 搜索 “无结果” · 超时")
        for line in (
            compact_step_line(partial),
            compact_step_line(failed),
            compact_step_line(timeout),
        ):
            self.assertNotIn("Tavily", line)
            self.assertNotIn("1234", line)
            self.assertNotIn("不应显示", line)

    def test_compact_fetch_status_uses_outcome(self) -> None:
        expected = {
            "success": "成功",
            "empty": "空正文",
            "insufficient_body": "正文不足",
            "error": "失败",
            "timeout": "超时",
        }
        for outcome, label in expected.items():
            with self.subTest(outcome=outcome):
                self.assertEqual(
                    compact_step_line(
                        {
                            "type": "web_fetch",
                            "step": 2,
                            "title": "页面",
                            "outcome": outcome,
                        }
                    ),
                    f"[2] 读取《页面》 · {label}",
                )

    def test_full_trace_shows_renderer_and_media_counts(self) -> None:
        trace = [
            {
                "type": "web_fetch",
                "step": 1,
                "title": "媒体页面",
                "final_url": "https://example.com/media",
                "outcome": "success",
                "content_chars": 500,
                "renderer": "playwright",
                "media_candidate_count": 4,
                "verified_media_count": 2,
            }
        ]

        rendered = "\n".join(trace_lines(trace))
        compact = compact_step_line(trace[0])

        self.assertIn("浏览器渲染", rendered)
        self.assertIn("媒体候选 4 个", rendered)
        self.assertIn("已验证媒体 2 个", rendered)
        self.assertNotIn("媒体候选", compact)
        self.assertNotIn("媒体候选 4 个", compact)

    def test_trace_lines_show_queries_providers_pages_and_stop(self) -> None:
        rendered = "\n".join(trace_lines(_trace()))

        self.assertIn("滑动变祖器 网页版 链接", rendered)
        self.assertIn("来源：Tavily / DeepSeek / Bing", rendered)
        self.assertIn("示例页面", rendered)
        self.assertIn("https://example.com/article", rendered)
        self.assertIn("成功", rendered)
        self.assertIn("空正文", rendered)
        self.assertIn("停止：", rendered)
        self.assertNotIn("provider_status", rendered)
        self.assertNotIn("count=", rendered)
        self.assertNotIn("候选理解", rendered)
        self.assertNotIn("完整正文不得出现在轨迹里", rendered)

    def test_trace_step_returns_only_requested_complete_step(self) -> None:
        state = SessionState()
        state.record_turn("问题", "回答", _trace())

        lines, total = state.trace_step(2)
        missing, missing_total = state.trace_step(9)
        empty, empty_total = SessionState().trace_step(1)

        rendered = "\n".join(lines)
        self.assertEqual(total, 3)
        self.assertIn("示例页面", rendered)
        self.assertIn("https://example.com/article", rendered)
        self.assertNotIn("滑动变祖器 网页版 链接", rendered)
        self.assertEqual(missing, [])
        self.assertEqual(missing_total, 3)
        self.assertEqual(empty, [])
        self.assertEqual(empty_total, 0)

    def test_trace_markdown_escapes_page_text_and_rejects_unsafe_links(self) -> None:
        trace = [
            {
                "type": "web_fetch",
                "step": 1,
                "title": "<script>alert(1)</script> [伪造](https://evil.example)",
                "final_url": "javascript:alert(1)",
                "outcome": "success",
                "content_chars": 10,
                "elapsed_ms": 10,
            },
            {
                "type": "stop",
                "step": 2,
                "message": "</div><div>伪造控件",
                "valid_content_count": 0,
                "elapsed_ms": 10,
            },
        ]

        rendered = trace_markdown(trace)

        self.assertNotIn("<script>", rendered)
        self.assertNotIn("</div>", rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn("（链接不可用）", rendered)

    def test_trace_rendering_strips_terminal_control_characters(self) -> None:
        trace = [
            {
                "type": "web_fetch",
                "step": 1,
                "title": "正常\x1b[31m标题\x07",
                "final_url": "https://example.com/control",
                "outcome": "success",
                "content_chars": 10,
                "elapsed_ms": 10,
            }
        ]

        plain = "\n".join(trace_lines(trace))
        markdown = trace_markdown(trace)
        self.assertNotIn("\x1b", plain)
        self.assertNotIn("\x07", plain)
        self.assertNotIn("\x1b", markdown)
        self.assertNotIn("\x07", markdown)

    def test_trace_markdown_keeps_full_link_target_and_omits_body(self) -> None:
        long_url = (
            "https://example.com/" + "a" * 120 + "?page=2&q=test"
        )
        trace = [
            {
                "type": "web_fetch",
                "step": 1,
                "title": "长链接页面",
                "final_url": long_url,
                "outcome": "success",
                "content_chars": 1200,
                "elapsed_ms": 100,
                "content": "SECRET-BODY",
                "reason": "SECRET-REASON",
            },
            {
                "type": "stop",
                "step": 2,
                "message": "证据足够",
                "valid_content_count": 1,
                "elapsed_ms": 100,
            },
        ]

        rendered = trace_markdown(trace)

        self.assertIn(f"[长链接页面]({long_url})", rendered)
        self.assertNotIn("SECRET-BODY", rendered)
        self.assertNotIn("SECRET-REASON", rendered)

    def test_answer_preview_uses_first_sentence_and_strips_markdown(self) -> None:
        preview = answer_preview(
            "## 结论\n\n**报道**提到[来源](https://example.com/a) "
            "以及 https://example.com/b 的细节。第二句不应出现。",
        )

        self.assertNotIn("#", preview)
        self.assertNotIn("**", preview)
        self.assertNotIn("https://", preview)
        self.assertNotIn("](", preview)
        self.assertIn("报道提到来源", preview)
        self.assertTrue(preview.endswith("。"))
        self.assertNotIn("第二句", preview)

    def test_answer_preview_handles_punctuation_and_long_first_sentence(self) -> None:
        long_first = "这" * 70 + "。" + "后续句子。"
        preview = answer_preview(long_first)
        short = answer_preview("- 第一句很短。 - 第二句不应出现。")

        self.assertEqual(len(preview), 60)
        self.assertTrue(preview.endswith("…"))
        self.assertNotIn("后续句子", preview)
        self.assertEqual(short, "第一句很短。")

    def test_answer_preview_empty_text(self) -> None:
        self.assertEqual(answer_preview(""), "（无回答内容）")
        self.assertEqual(answer_preview("```\n```"), "（无回答内容）")


class SessionStateTests(unittest.TestCase):
    def test_empty_state_messages(self) -> None:
        state = SessionState()

        self.assertEqual(state.trace_lines(), ["暂无检索过程"])
        self.assertEqual(state.trace_markdown(), "暂无检索过程")
        self.assertEqual(state.history_lines(), ["暂无历史对话"])

    def test_history_is_limited_to_fifteen_and_ordered_old_to_new(self) -> None:
        state = SessionState()
        for index in range(1, 18):
            state.record_turn(f"问题 {index}", f"回答 {index}")

        lines = state.history_lines()
        rendered = "\n".join(lines)
        self.assertEqual(state.max_history, 15)
        self.assertIn("最近 15 组问答（从旧到新）", rendered)
        self.assertIn("[1] 用户：问题 3", rendered)
        self.assertIn("[15] 用户：问题 17", rendered)
        self.assertNotIn("问题 2", rendered)

    def test_empty_question_is_not_recorded(self) -> None:
        state = SessionState()
        state.record_turn("   ", "不应记录")

        self.assertEqual(state.history_lines(), ["暂无历史对话"])

    def test_music_turn_does_not_overwrite_last_web_trace(self) -> None:
        state = SessionState()
        web_trace = _trace()
        state.record_turn("联网问题", "联网回答", web_trace)
        state.record_turn("国风 按热度 前5", "音乐回答", [])

        self.assertTrue(state.last_trace)
        self.assertIn("示例页面", "\n".join(state.trace_lines()))
        self.assertIn("联网问题", "\n".join(state.history_lines()))
        self.assertIn("国风 按热度 前5", "\n".join(state.history_lines()))

    def test_offline_or_failure_answer_is_kept_as_real_result(self) -> None:
        state = SessionState()
        state.record_turn(
            "搜索最新网页",
            "当前为离线规则模式，无法执行真实网页搜索。",
        )

        rendered = "\n".join(state.history_lines())
        self.assertIn("离线规则模式", rendered)
        self.assertIn("答：当前为离线规则模式", rendered)
        self.assertNotIn("Agent：", rendered)
        self.assertEqual(state.last_trace, ())

    def test_history_does_not_include_tool_or_system_payloads(self) -> None:
        state = SessionState()
        state.record_turn(
            "问题",
            "最终回答",
            _trace(),
        )

        rendered = "\n".join(state.history_lines())
        self.assertNotIn("tool_call_id", rendered)
        self.assertNotIn("系统提示", rendered)
        self.assertNotIn("完整正文不得出现在轨迹里", rendered)
        self.assertNotIn("Authorization", rendered)


if __name__ == "__main__":
    unittest.main()
