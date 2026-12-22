from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from interactive_cli import (  # noqa: E402
    availability_label,
    display_download_path,
    interactive_login,
    permission_label,
    persist_trace,
    render_event,
    render_trace_command,
)
from tuneagent.agent.events import AgentEvent, EventKind  # noqa: E402
from tuneagent.agent.session_view import SessionState  # noqa: E402


class InteractiveCLITests(unittest.TestCase):
    def test_availability_labels(self) -> None:
        self.assertEqual(availability_label(0)[0], "免费")
        self.assertEqual(availability_label(1)[0], "VIP 歌曲")
        self.assertEqual(availability_label(4)[0], "付费专辑")
        self.assertEqual(availability_label(8)[0], "VIP/版权受限")
        self.assertEqual(availability_label(None)[0], "权限未知")
        self.assertEqual(permission_label("not_checked")[0], "未检测")
        self.assertEqual(permission_label("restricted")[0], "当前账号不可下载")

    def test_download_path_is_relative_and_posix_style(self) -> None:
        path = PROJECT_ROOT / "downloads" / "song.mp3"
        self.assertEqual(display_download_path(path), "downloads/song.mp3")

    def test_download_success_has_required_server_message(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=240)
        render_event(
            console,
            AgentEvent(
                kind=EventKind.DOWNLOAD_RESULT,
                data={
                    "path": str(PROJECT_ROOT / "downloads" / "song.mp3"),
                },
            ),
        )
        rendered = output.getvalue()
        self.assertIn(
            "✅ 文件已保存至服务器的 downloads/song.mp3。"
            "如果您使用 VS Code 远程连接，请在左侧文件树中右键该文件"
            "选择 Download 下载到本地",
            rendered,
        )

    def test_interactive_login_uses_hidden_input_without_printing_secret(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=160)
        calls: list[str] = []

        class FakeAuthService:
            def login_with_cookie(self, raw_cookie: str) -> SimpleNamespace:
                calls.append(raw_cookie)
                return SimpleNamespace(
                    cookie_path=PROJECT_ROOT / ".netease_cookie"
                )

        with patch(
            "interactive_cli.getpass.getpass",
            return_value="MUSIC_U=top-secret",
        ):
            interactive_login(console, FakeAuthService())  # type: ignore[arg-type]

        self.assertEqual(calls, ["MUSIC_U=top-secret"])
        self.assertIn("Cookie 已安全保存到 .netease_cookie", output.getvalue())
        self.assertNotIn("top-secret", output.getvalue())

    def test_cli_source_contains_no_system_file_picker(self) -> None:
        source = (SCRIPTS_DIR / "interactive_cli.py").read_text(encoding="utf-8")
        forbidden = (
            "tkinter",
            "filedialog",
            "askopenfilename",
            "askdirectory",
            "type=\"file\"",
        )
        for marker in forbidden:
            self.assertNotIn(marker.lower(), source.lower())

    def test_persist_trace_writes_only_non_empty_trace(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=160)
        trace = ({"type": "web_search", "step": 1, "query": "q"},)
        with patch(
            "interactive_cli.append_trace_turn",
            return_value=PROJECT_ROOT
            / "data"
            / "traces"
            / "recent_turns.jsonl",
        ) as append_mock:
            saved = persist_trace(
                console,
                "问题",
                "答案",
                trace,
            )
            skipped = persist_trace(console, "问题", "答案", ())
        self.assertTrue(saved)
        self.assertFalse(skipped)
        append_mock.assert_called_once_with("问题", "答案", trace)

    def test_persist_trace_failure_does_not_raise(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=160)
        with patch(
            "interactive_cli.append_trace_turn",
            side_effect=OSError("disk full"),
        ):
            saved = persist_trace(
                console,
                "问题",
                "答案",
                ({"type": "web_search"},),
            )
        self.assertFalse(saved)
        self.assertIn("检索过程保存失败", output.getvalue())

    def test_verbose_command_is_fully_removed(self) -> None:
        import interactive_cli

        source = (SCRIPTS_DIR / "interactive_cli.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("/verbose", interactive_cli.COMMANDS)
        self.assertNotIn("/verbose", source)
        self.assertNotIn("Verbose 检索诊断", source)
        self.assertNotIn("provider_status", source)

    def test_trace_and_history_commands_are_documented(self) -> None:
        import interactive_cli

        source = (SCRIPTS_DIR / "interactive_cli.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("/trace", interactive_cli.COMMANDS)
        self.assertIn("/history", interactive_cli.COMMANDS)
        self.assertNotIn("/quit", interactive_cli.COMMANDS)
        self.assertIn("/exit", interactive_cli.COMMANDS)
        self.assertIn("/trace 3` 查看单步", source)
        self.assertIn("查看最近 15 组问答", source)
        self.assertIn('if lowered == "/exit":', source)
        self.assertNotIn("/quit", source)
        self.assertIn("/trace 3", source)
        self.assertIn("检索完成", "".join(
            (PROJECT_ROOT / "tuneagent" / "agent" / "session_view.py")
            .read_text(encoding="utf-8")
            .splitlines()
        ))

    def test_trace_command_renders_single_step(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=200)
        state = SessionState()
        state.last_trace = (
            {
                "type": "web_search",
                "step": 1,
                "query": "第一步",
                "provider_status": {
                    "tavily": {"status": "success", "count": 1}
                },
            },
            {
                "type": "web_fetch",
                "step": 2,
                "title": "目标页面",
                "final_url": "https://example.com/target",
                "outcome": "success",
                "content_chars": 100,
            },
            {
                "type": "stop",
                "step": 3,
                "message": "完成",
                "elapsed_ms": 1000,
            },
        )

        render_trace_command(console, state, "2")

        rendered = output.getvalue()
        self.assertIn("目标页面", rendered)
        self.assertIn("https://example.com/target", rendered)
        self.assertNotIn("第一步", rendered)

    def test_trace_command_out_of_range_reports_total(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=200)
        state = SessionState()
        state.last_trace = (
            {
                "type": "web_search",
                "step": 1,
                "query": "唯一一步",
                "provider_status": {},
            },
        )

        render_trace_command(console, state, "9")

        self.assertIn("步骤 9 不存在", output.getvalue())
        self.assertIn("共 1 步", output.getvalue())

    def test_trace_command_without_history_is_friendly(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=200)

        render_trace_command(console, SessionState(), "1")

        self.assertIn("暂无检索过程", output.getvalue())

    def test_render_event_ignores_web_research_steps(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=200)

        render_event(
            console,
            AgentEvent(
                kind=EventKind.STATUS,
                message="内部 provider_status Tavily 6 count=6",
                data={
                    "web_research": {
                        "type": "web_search",
                        "step": 1,
                        "query": "不应直接显示",
                    }
                },
            ),
        )

        self.assertEqual(output.getvalue(), "")

    def test_offline_fallback_renders_original_bad_request_detail(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=240)
        detail = "messages: tool_call_id is missing"

        render_event(
            console,
            AgentEvent(
                kind=EventKind.OFFLINE_FALLBACK,
                message=(
                    "在线模型不可用，已降级为离线规则模式："
                    f"deepseek-flash 请求失败（HTTP 400）：{detail}"
                ),
            ),
        )

        self.assertIn(detail, output.getvalue())


if __name__ == "__main__":
    unittest.main()
