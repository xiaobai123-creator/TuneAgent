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
    render_event,
)
from tuneagent.agent.events import AgentEvent, EventKind  # noqa: E402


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

    def test_concise_research_step_hides_body_and_candidates(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=200)
        body = "完整正文不得打印到 CLI。"
        render_event(
            console,
            AgentEvent(
                kind=EventKind.STATUS,
                data={
                    "web_research": {
                        "type": "web_fetch",
                        "step": 2,
                        "url": "https://example.com/article",
                        "title": "示例文章",
                        "outcome": "success",
                        "valid_content": True,
                        "content_chars": 1200,
                        "elapsed_ms": 1234,
                        "reason": "搜索摘要不足以确认，继续读取原始页面",
                        "content": body,
                        "diagnostics": {
                            "requested_url": "https://example.com/article",
                            "candidates": [
                                {
                                    "title": "候选",
                                    "url": "https://example.com/hidden",
                                }
                            ],
                        },
                    }
                },
            ),
        )
        rendered = output.getvalue()
        self.assertIn("[2] 读取 《示例文章》 · 成功 · 正文 1200 字 · 1.2s", rendered)
        self.assertIn("理由：搜索摘要不足以确认", rendered)
        self.assertNotIn(body, rendered)
        self.assertNotIn("https://example.com/hidden", rendered)

    def test_verbose_research_step_shows_diagnostics_without_body(self) -> None:
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, width=240)
        secret_body = "这段正文不应出现。"
        render_event(
            console,
            AgentEvent(
                kind=EventKind.STATUS,
                data={
                    "web_research": {
                        "type": "web_search",
                        "step": 1,
                        "query": "测试查询",
                        "deduped_count": 2,
                        "elapsed_ms": 900,
                        "reason": "现有结果不足以核验，继续检索",
                        "provider_status": {
                            "tavily": {
                                "label": "Tavily",
                                "status": "error",
                                "count": 0,
                                "error": "network unreachable",
                                "error_type": "network",
                            },
                            "deepseek": {
                                "label": "DeepSeek",
                                "status": "success",
                                "count": 2,
                                "error": "",
                                "error_type": "",
                            },
                        },
                        "diagnostics": {
                            "candidates": [
                                {
                                    "title": "候选标题",
                                    "url": "https://example.com/candidate",
                                    "source": "deepseek",
                                    "sources": ["deepseek"],
                                }
                            ],
                            "content": secret_body,
                        },
                    }
                },
            ),
            verbose=True,
        )
        rendered = output.getvalue()
        self.assertIn("provider Tavily: error", rendered)
        self.assertIn("network unreachable", rendered)
        self.assertIn("https://example.com/candidate", rendered)
        self.assertNotIn(secret_body, rendered)
        self.assertNotIn("Authorization", rendered)

    def test_help_and_commands_document_verbose_toggle(self) -> None:
        source = (SCRIPTS_DIR / "interactive_cli.py").read_text(encoding="utf-8")
        self.assertIn('"/verbose"', source)
        self.assertIn("Verbose 检索诊断", source)
        self.assertIn("/verbose` 开关检索诊断信息", source)


if __name__ == "__main__":
    unittest.main()
