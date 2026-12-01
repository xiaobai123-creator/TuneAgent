"""Framework-independent search service used by the TuneAgent Web UI."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.intent_parser import IntentParseError, SearchIntent, parse_intent
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMNoModelsError,
    LLMClientError,
)
from tuneagent.agent.session_view import trace_markdown, trace_summary
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.cleaning.pipeline import CleaningPipeline, CleaningReport
from tuneagent.platforms.base import AdapterError, PlatformAdapter
from tuneagent.platforms.mock import MockNeteaseAdapter

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLATFORM_LABEL = "网易云 Mock"
RESULT_HEADERS = (
    "序号",
    "歌名",
    "歌手",
    "专辑",
    "时长",
    "fee",
    "收费属性",
    "账号权限",
)


@dataclass(frozen=True, slots=True)
class UIResult:
    success: bool
    rows: list[list[str | int]]
    status_markdown: str
    report_markdown: str
    intent: SearchIntent | None = None
    report: CleaningReport | None = None


@dataclass(frozen=True, slots=True)
class UIWebResult:
    final_answer: str
    summary: str
    trace_markdown: str


def create_web_agent_engine(
    project_root: str | Path | None = None,
) -> AgentEngine:
    """Create a fresh AgentEngine for one UI request/session."""

    root = Path(project_root or PROJECT_ROOT).resolve()
    try:
        llm_client: LLMClient | None = LLMClient.from_default_config()
    except (FileNotFoundError, LLMNoModelsError, ValueError):
        llm_client = None
    tools = MusicToolExecutor(root, adapter_mode="auto")
    return AgentEngine(llm_client, tools)


def run_web_query(
    request_text: str,
    *,
    engine: AgentEngine | None = None,
    project_root: str | Path | None = None,
) -> UIWebResult:
    """Run one real Agent turn for the Web UI without exposing events."""

    if not request_text or not request_text.strip():
        return UIWebResult(
            final_answer="请输入一个联网问题。",
            summary="",
            trace_markdown="暂无检索过程",
        )
    active_engine = engine or create_web_agent_engine(project_root)
    try:
        result = active_engine.run_turn(request_text.strip())
    except (LLMClientError, OSError, RuntimeError, ValueError) as error:
        return UIWebResult(
            final_answer=(
                "### 无法完成检索\n\n"
                f"Agent 运行失败：{type(error).__name__}"
            ),
            summary="",
            trace_markdown="暂无检索过程",
        )
    trace = result.research_trace
    return UIWebResult(
        final_answer=result.final_text or "请求已处理完成。",
        summary=trace_summary(trace, hint=""),
        trace_markdown=trace_markdown(trace),
    )


def available_platforms() -> tuple[str, ...]:
    """Return the platform labels currently available to the UI."""
    return (DEFAULT_PLATFORM_LABEL,)


def format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return "--:--"
    total_seconds = max(duration_ms, 0) // 1000
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}"


def _adapter_for_platform(
    platform_label: str,
    fixture_path: str | Path | None,
) -> PlatformAdapter:
    if platform_label == DEFAULT_PLATFORM_LABEL:
        adapter = MockNeteaseAdapter()
        if fixture_path is not None:
            adapter = MockNeteaseAdapter(fixture_path=fixture_path)
        return adapter
    supported = "、".join(available_platforms())
    raise ValueError(f"暂不支持平台“{platform_label}”，当前可选：{supported}")


def _failure(message: str) -> UIResult:
    return UIResult(
        success=False,
        rows=[],
        status_markdown=f"### 无法完成搜索\n\n{message}",
        report_markdown="",
    )


def _report_markdown(result_report: CleaningReport, candidate_count: int) -> str:
    shortfall = ""
    if result_report.final_count < result_report.target_limit:
        shortfall = (
            f"\n\n> 目标为 {result_report.target_limit} 首，"
            f"但只有 {result_report.final_count} 首可用歌曲。"
        )
    return f"""### 清洗漏斗

`{result_report.summary()}`

| 阶段 | 数量 |
|---|---:|
| 原始候选 | {result_report.raw_count} |
| 去重后 | {result_report.deduplicated_count} |
| 免费歌曲 | {result_report.free_count} |
| VIP 歌曲 | {result_report.vip_count} |
| 付费专辑 | {result_report.paid_count} |
| 费用未知 | {result_report.unknown_fee_count} |
| 最终结果 | {result_report.final_count} |

- 重复记录：{result_report.duplicate_count}
- 权限未检测：{result_report.permission_unknown_count}
- 候选请求数量：{candidate_count}

### 排序依据

- **实际排序指标：** {result_report.sort_metric_name}
- **回退说明：** {result_report.sort_fallback_reason}{shortfall}
"""


def run_search(
    request_text: str,
    platform_label: str = DEFAULT_PLATFORM_LABEL,
    *,
    fixture_path: str | Path | None = None,
) -> UIResult:
    """Run intent parsing, platform search, and cleaning without UI imports."""
    if not request_text or not request_text.strip():
        return _failure("请输入搜索请求，例如：`国风 按热度 前15`。")

    try:
        intent = parse_intent(request_text)
        adapter = _adapter_for_platform(platform_label, fixture_path)
        candidate_limit = min(100, intent.limit * 3)
        candidates = adapter.search(
            intent.keyword,
            intent.sort_by,
            candidate_limit,
        )
    except (AdapterError, IntentParseError, OSError, ValueError) as error:
        return _failure(str(error))

    result = CleaningPipeline().run(
        candidates,
        sort_by=intent.sort_by,
        limit=intent.limit,
    )
    rows = [
        [
            index,
            song.title,
            song.artist,
            song.album or "未知专辑",
            format_duration(song.duration_ms),
            song.fee if song.fee is not None else "-",
            song.fee_label,
            "未检测",
        ]
        for index, song in enumerate(result.songs, start=1)
    ]
    report_markdown = _report_markdown(result.report, len(candidates))

    if not candidates:
        return UIResult(
            success=False,
            rows=[],
            status_markdown=(
                "### 没有找到结果\n\n"
                "请尝试其它关键词，或确认 Mock 数据文件是否可用。"
            ),
            report_markdown=report_markdown,
            intent=intent,
            report=result.report,
        )
    if not result.songs:
        return UIResult(
            success=False,
            rows=[],
            status_markdown=(
                "### 没有搜索结果\n\n"
                "当前筛选条件下没有可展示歌曲。"
            ),
            report_markdown=report_markdown,
            intent=intent,
            report=result.report,
        )

    shortfall = ""
    if result.report.final_count < result.report.target_limit:
        shortfall = (
            f" 当前仅有 {result.report.final_count} 首歌曲，"
            f"少于目标 {result.report.target_limit} 首。"
        )
    return UIResult(
        success=True,
        rows=rows,
        status_markdown=(
            f"### 搜索完成\n\n已返回 {result.report.final_count} 首歌曲，"
            "账号下载权限未检测。"
            f"{shortfall}"
        ),
        report_markdown=report_markdown,
        intent=intent,
        report=result.report,
    )
