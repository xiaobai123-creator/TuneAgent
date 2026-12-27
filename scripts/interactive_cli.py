#!/usr/bin/env python3
"""Qwen-style interactive TuneAgent CLI."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path
from typing import Any, Mapping

from _bootstrap import ensure_project_root_on_path

PROJECT_ROOT = ensure_project_root_on_path()

try:
    from dotenv import load_dotenv
    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.history import FileHistory
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError as error:
    print(
        "交互式 CLI 依赖未安装。请执行：\n"
        "python -m pip install -e '.[agent,real]'",
        file=sys.stderr,
    )
    raise SystemExit(1) from error

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import AgentEvent, EventKind
from tuneagent.agent.research import AgentLimits
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMClientError,
    LLMNoModelsError,
)
from tuneagent.agent.session_view import (
    SessionState,
    compact_step_line,
    trace_summary,
)
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.agent.trace_store import append_trace_turn
from tuneagent.cleaning.models import Song, fee_label
from tuneagent.platforms.netease_auth import NeteaseAuthService
from tuneagent.platforms.real_download import RealDownloadError

APP_VERSION = "0.1.0"
DEFAULT_PROMPT = "国风 按热度 前15"
COMMANDS = ("/help", "/model", "/login", "/trace", "/history", "/clear", "/exit")
_BANNER_LINES = (
    " _____ _   _ _   _ _____    _    ____ _____ _   _ _____",
    "|_   _| | | | \\ | | ____|  / \\  / ___| ____| \\ | |_   _|",
    "  | | | | | |  \\| |  _|   / _ \\| |  _|  _| |  \\| | | |",
    "  | | | |_| | |\\  | |___ / ___ \\ |_| | |___| |\\  | | |",
    "  |_|  \\___/|_| \\_|_____/_/   \\_\\____|_____|_| \\_| |_|",
)
_BANNER_WIDTH = max(len(line) for line in _BANNER_LINES)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _gradient_text(value: str, start: str, end: str) -> Text:
    start_rgb = _hex_to_rgb(start)
    end_rgb = _hex_to_rgb(end)
    result = Text()
    denominator = max(len(value) - 1, 1)
    for index, character in enumerate(value):
        ratio = index / denominator
        rgb = tuple(
            round(start_rgb[channel] + (end_rgb[channel] - start_rgb[channel]) * ratio)
            for channel in range(3)
        )
        result.append(character, style=f"bold #{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
    return result


def render_banner(console: Console, engine: AgentEngine) -> None:
    padding = max(0, (console.width - _BANNER_WIDTH) // 2)
    for line in _BANNER_LINES:
        console.print(
            Text(" " * padding) + _gradient_text(line, "#2ee6ff", "#f06cff")
        )

    status = Table.grid(padding=(0, 2))
    status.add_column(style="bold cyan", no_wrap=True)
    status.add_column(style="white")
    status.add_row("Version", APP_VERSION)
    status.add_row("Model", engine.current_model_name)
    status.add_row(
        "Mode",
        "Netease live search" if engine.online else "Offline Mock fallback",
    )
    status.add_row("Commands", "/model  /login  /trace  /history  /clear  /help  /exit")
    console.print(
        Panel(
            status,
            title="[bold magenta]TuneAgent[/bold magenta]",
            border_style="bright_blue",
            padding=(1, 2),
        )
    )
    console.print(
        "[dim]提示：直接输入自然语言，例如 "
        f"[/dim][cyan]{DEFAULT_PROMPT}[/cyan]"
    )


def format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return "--:--"
    total_seconds = max(duration_ms, 0) // 1000
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}"


def availability_label(fee: Any) -> tuple[str, str]:
    numeric_fee = (
        fee if isinstance(fee, int) and not isinstance(fee, bool) else None
    )
    label = fee_label(numeric_fee)
    styles = {
        "免费": "green",
        "VIP 歌曲": "yellow",
        "付费专辑": "magenta",
        "VIP/版权受限": "red",
        "权限未知": "dim",
    }
    return label, styles[label]


def permission_label(status: Any) -> tuple[str, str]:
    labels = {
        "not_checked": ("未检测", "dim"),
        "accessible": ("当前账号可下载", "green"),
        "restricted": ("当前账号不可下载", "red"),
        "not_logged_in": ("未登录/未检测", "yellow"),
        "error": ("检测失败", "red"),
    }
    return labels.get(str(status), ("未检测", "dim"))


def display_download_path(raw_path: Any) -> str:
    path = Path(str(raw_path)).expanduser()
    try:
        relative_path = path.resolve().relative_to(PROJECT_ROOT)
    except (OSError, ValueError):
        relative_path = path
    return relative_path.as_posix()


def render_search_result(
    console: Console,
    data: Mapping[str, Any],
) -> None:
    report = data.get("report")
    songs = data.get("songs")
    if not isinstance(report, dict) or not isinstance(songs, list):
        return

    table = Table(
        title="搜索结果（收费属性与账号权限分离）",
        header_style="bold magenta",
        border_style="bright_blue",
        show_lines=False,
    )
    table.add_column("#", justify="right", style="cyan", no_wrap=True)
    table.add_column("ID", justify="right", style="dim", no_wrap=True)
    table.add_column("歌名", style="bold white")
    table.add_column("歌手", style="bright_cyan")
    table.add_column("专辑", style="white")
    table.add_column("时长", justify="right")
    table.add_column("fee", justify="right")
    table.add_column("收费属性", no_wrap=True)
    table.add_column("账号权限", no_wrap=True)

    for index, raw_song in enumerate(songs, start=1):
        if not isinstance(raw_song, dict):
            continue
        fee = raw_song.get("fee", "-")
        fee_property, fee_style = availability_label(fee)
        permission, permission_style = permission_label(
            raw_song.get("permission_status", "not_checked")
        )
        table.add_row(
            Text(str(index)),
            Text(str(raw_song.get("id", "-"))),
            Text(str(raw_song.get("title", "-"))),
            Text(str(raw_song.get("artist", "-"))),
            Text(str(raw_song.get("album") or "未知专辑")),
            Text(format_duration(raw_song.get("duration_ms"))),
            Text(str(fee)),
            Text(fee_property, style=fee_style),
            Text(permission, style=permission_style),
        )
    console.print(table)

    summary = str(report.get("summary", "")).strip()
    if summary:
        console.print(f"[bold green]{summary}[/bold green]")
    console.print(
        "[dim]排序指标：[/dim]"
        f"[cyan]{report.get('sort_metric_name', '-')}[/cyan]"
    )
    console.print(
        "[dim]说明：[/dim]"
        f"{report.get('sort_fallback_reason', '-')}"
    )
    fallback_reason = data.get("fallback_reason")
    if fallback_reason:
        console.print(f"[yellow]数据源降级：{fallback_reason}[/yellow]")


def render_event(console: Console, event: AgentEvent) -> None:
    if event.kind == EventKind.STATUS and isinstance(
        event.data.get("web_research"),
        Mapping,
    ):
        return
    if event.kind == EventKind.ASSISTANT_MESSAGE:
        console.print(Panel(Markdown(event.message), border_style="bright_blue"))
    elif event.kind == EventKind.SEARCH_RESULT:
        render_search_result(console, event.data)
    elif event.kind == EventKind.MODEL_SWITCH:
        console.print(f"[bold yellow]{event.message}[/bold yellow]")
    elif event.kind == EventKind.TOOL_STARTED:
        console.print(f"[dim cyan]>> {event.message}[/dim cyan]")
    elif event.kind == EventKind.OFFLINE_FALLBACK:
        console.print(f"[yellow]{event.message}[/yellow]")
    elif event.kind == EventKind.ERROR:
        console.print(f"[bold red]错误：{event.message}[/bold red]")
    elif event.kind == EventKind.STATUS:
        console.print(f"[cyan]{event.message}[/cyan]")
    elif event.kind == EventKind.DOWNLOAD_RESULT:
        saved_path = display_download_path(event.data.get("path", "-"))
        console.print(
            f"✅ 文件已保存至服务器的 {saved_path}。"
            "如果您使用 VS Code 远程连接，请在左侧文件树中右键该文件"
            "选择 Download 下载到本地"
        )


def render_models(console: Console, engine: AgentEngine) -> None:
    views = engine.model_views()
    if not views:
        console.print("[yellow]当前为离线规则模式，没有加载在线模型。[/yellow]")
        return
    table = Table(title="模型配置", border_style="bright_blue")
    table.add_column("#", justify="right")
    table.add_column("名称")
    table.add_column("模型")
    table.add_column("API Key")
    table.add_column("状态")
    for view in views:
        table.add_row(
            str(view.index),
            view.name,
            view.model,
            "已配置" if view.configured else "未配置",
            "当前" if view.current else "",
        )
    console.print(table)
    console.print("[dim]切换模型：/model <序号或名称>[/dim]")


def _print_trace_lines(console: Console, lines: list[str]) -> None:
    for line in lines:
        style = "bold yellow" if line.startswith("停止：") else "cyan"
        console.print(Text(line, style=style))


def render_trace_command(
    console: Console,
    session_state: SessionState,
    argument: str = "",
) -> None:
    selector = argument.strip()
    if not selector:
        _print_trace_lines(console, session_state.trace_lines())
        return
    if not selector.isdigit() or int(selector) <= 0:
        console.print(
            "[yellow]用法：/trace 或 /trace <步骤序号>[/yellow]"
        )
        return

    number = int(selector)
    lines, total = session_state.trace_step(number)
    if total == 0:
        console.print("暂无检索过程")
    elif not lines:
        console.print(
            f"[yellow]步骤 {number} 不存在；本次检索共 {total} 步。"
            "可用 /trace 查看全部。[/yellow]"
        )
    else:
        _print_trace_lines(console, lines)


def interactive_login(
    console: Console,
    auth_service: NeteaseAuthService,
) -> None:
    try:
        raw_cookie = getpass.getpass(
            "请粘贴网易云 Cookie（MUSIC_U=... 或仅 MUSIC_U 值）: "
        )
    except (EOFError, KeyboardInterrupt):
        console.print("[yellow]已取消登录。[/yellow]")
        return
    if not raw_cookie.strip():
        console.print("[yellow]Cookie 不能为空。[/yellow]")
        return

    try:
        with console.status("[cyan]正在验证网易云登录状态...", spinner="dots"):
            result = auth_service.login_with_cookie(raw_cookie)
    except (OSError, RealDownloadError, ValueError) as error:
        console.print(f"[bold red]登录失败：{error}[/bold red]")
        console.print("[dim]原 Cookie 文件未被覆盖。[/dim]")
        return

    try:
        display_path = result.cookie_path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        display_path = result.cookie_path.as_posix()
    if display_path != ".netease_cookie":
        display_path = Path(display_path).name
    console.print("[bold green]网易云登录验证成功。[/bold green]")
    console.print(f"[green]Cookie 已安全保存到 {display_path}[/green]")


def persist_trace(
    console: Console,
    question: str,
    final_text: str,
    research_trace: Any,
) -> bool:
    if not research_trace:
        return False
    try:
        saved = append_trace_turn(question, final_text, research_trace)
    except Exception:
        console.print("[yellow]检索过程保存失败，已跳过。[/yellow]")
        return False
    return saved is not None


def main() -> int:
    load_dotenv(
        dotenv_path=PROJECT_ROOT / ".env",
        override=False,
        encoding="utf-8",
    )
    console = Console(safe_box=True)

    try:
        llm_client = LLMClient.from_default_config()
        if not llm_client.has_any_api_key():
            console.print(
                "[yellow]未检测到模型 API Key，将使用离线规则模式。[/yellow]"
            )
    except (FileNotFoundError, LLMNoModelsError, ValueError) as error:
        console.print(f"[yellow]在线模型未加载：{error}[/yellow]")
        llm_client = None

    tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="auto")
    engine = AgentEngine(
        llm_client,
        tools,
        limits=AgentLimits(
            max_web_fetches=12,
            max_web_searches=5,
            max_turn_seconds=150,
        ),
    )
    auth_service = NeteaseAuthService(PROJECT_ROOT)
    render_banner(console, engine)
    session_state = SessionState()

    history_path = PROJECT_ROOT / ".tuneagent_history"
    session: PromptSession[str] = PromptSession(
        history=FileHistory(str(history_path)),
        auto_suggest=AutoSuggestFromHistory(),
        completer=WordCompleter(COMMANDS, sentence=True),
    )
    prompt_text = HTML(
        "<ansicyan><b>TuneAgent</b></ansicyan> "
        "<ansimagenta>&gt;</ansimagenta> "
    )

    def confirm_download(song_id: int) -> bool:
        answer = session.prompt(
            HTML(
                f"<ansiyellow>确认下载歌曲 ID {song_id}? "
                "[y/N]: </ansiyellow>"
            )
        )
        return answer.strip().lower() in {"y", "yes"}

    while True:
        try:
            user_text = session.prompt(prompt_text).strip()
        except KeyboardInterrupt:
            console.print("[dim]已取消当前输入[/dim]")
            continue
        except EOFError:
            console.print("\n[dim]再见。[/dim]")
            return 0

        lowered = user_text.lower()
        if lowered == "/exit":
            console.print("[dim]再见。[/dim]")
            return 0
        if lowered == "/help":
            console.print(
                Panel(
                    Markdown(
                        "**自然语言示例**\n\n"
                        f"- `{DEFAULT_PROMPT}`（默认展示全部）\n"
                        "- `只要免费的国风歌曲，前10`\n"
                        "- `查看当前账号能下载的国风歌曲，前10`\n"
                        "- `搜一下国风最火的5首`\n"
                        "- `搜索 Python 最新稳定版的官方发布说明，"
                        "读取原文并总结，附来源链接`\n"
                        "- `下载第4条和第8条`（每首单独确认）\n"
                        "- `下载 3334714206`（离线模式）\n\n"
                        "**联网检索显示**\n\n"
                        "- 默认显示一行一个紧凑检索步骤和检索完成摘要\n"
                        "- `/trace` 查看最近一次完整检索过程\n"
                        "- `/trace 3` 只查看第 3 步完整详情\n"
                        "- `/history` 查看最近 15 组问答\n\n"
                        "**命令**\n\n"
                        "- `/model` 查看模型，`/model 2` 切换\n"
                        "- `/login` 录入并验证网易云 Cookie\n"
                        "- `/trace` 查看完整过程，`/trace 3` 查看单步\n"
                        "- `/history` 查看最近 15 组问答\n"
                        "- `/clear` 清屏并清空上下文与历史\n"
                        "- `/exit` 退出"
                    ),
                    border_style="bright_blue",
                )
            )
            continue
        if lowered == "/trace":
            render_trace_command(console, session_state)
            continue
        if lowered.startswith("/trace "):
            render_trace_command(
                console,
                session_state,
                user_text.split(maxsplit=1)[1],
            )
            continue
        if lowered == "/history":
            for line in session_state.history_lines():
                console.print(Text(line))
            continue
        if lowered == "/model":
            render_models(console, engine)
            continue
        if lowered.startswith("/model "):
            selector = user_text.split(maxsplit=1)[1]
            try:
                selected = engine.switch_model(selector)
            except LLMClientError as error:
                console.print(f"[red]{error}[/red]")
            else:
                console.print(f"[bold green]已切换模型：{selected}[/bold green]")
            continue
        if lowered == "/login":
            interactive_login(console, auth_service)
            continue
        if lowered == "/clear":
            console.clear()
            # 额外清掉滚动缓冲区（scrollback），达到 Linux `clear` 的效果
            sys.stdout.write("\x1b[3J")
            sys.stdout.flush()
            engine.reset_conversation()
            session_state = SessionState()
            console.print("[dim]已清屏并清空上下文与历史，可重新提问。[/dim]")
            continue
        if user_text.startswith("/"):
            console.print("[red]未知命令，输入 /help 查看帮助。[/red]")
            continue

        last_progress_bucket = -1
        research_started = False
        final_text_holder = [""]

        def handle_event(event: AgentEvent) -> None:
            nonlocal last_progress_bucket, research_started
            if (
                event.kind == EventKind.STATUS
                and isinstance(event.data.get("web_research"), Mapping)
            ):
                if not research_started:
                    console.print(
                        "[cyan]正在搜索并阅读来源…[/cyan]"
                    )
                    research_started = True
                line = compact_step_line(
                    event.data["web_research"]
                )
                if line:
                    console.print(Text(line, style="cyan"))
                return
            if (
                event.kind == EventKind.TOOL_STARTED
                and event.data.get("tool") in {"web_search", "web_fetch"}
            ):
                return
            if event.kind == EventKind.ASSISTANT_MESSAGE:
                final_text_holder[0] = event.message
                return
            if event.kind == EventKind.DOWNLOAD_PROGRESS:
                downloaded = int(event.data.get("downloaded", 0))
                total_value = event.data.get("total")
                total = int(total_value) if total_value else None
                if total:
                    percent = min(100, int(downloaded * 100 / total))
                    bucket = percent // 10
                    if bucket != last_progress_bucket:
                        console.print(f"[cyan]下载进度：{percent}%[/cyan]")
                        last_progress_bucket = bucket
                else:
                    console.print(
                        f"[cyan]已下载：{downloaded / 1024:.1f} KiB[/cyan]"
                    )
                return
            render_event(console, event)

        try:
            turn_result = engine.run_turn(
                user_text,
                event_sink=handle_event,
                confirm_download=confirm_download,
            )
        except KeyboardInterrupt:
            message = "当前操作已取消。"
            console.print(f"[yellow]{message}[/yellow]")
            session_state.record_turn(user_text, message)
        except Exception as error:
            message = (
                f"Agent 运行错误：{type(error).__name__}: {error}"
            )
            console.print(f"[bold red]{message}[/bold red]")
            session_state.record_turn(user_text, message)
        else:
            final_text = turn_result.final_text or final_text_holder[0]
            session_state.record_turn(
                user_text,
                final_text,
                turn_result.research_trace,
            )
            summary = trace_summary(turn_result.research_trace)
            if summary:
                console.print(f"[bold green]{summary}[/bold green]")
            console.print(
                Panel(
                    Markdown(final_text or "请求已处理完成。"),
                    border_style="bright_blue",
                )
            )
            persist_trace(
                console,
                user_text,
                final_text,
                turn_result.research_trace,
            )


if __name__ == "__main__":
    raise SystemExit(main())
