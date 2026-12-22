#!/usr/bin/env python3
"""Render read-only Markdown diagnostics for Harness Bench task traces."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from _bootstrap import ensure_project_root_on_path

PROJECT_ROOT = ensure_project_root_on_path()

from tuneagent.agent.grounding import extract_urls  # noqa: E402

ANSWER_PREVIEW_CHARS = 200
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SENSITIVE_QUERY_PARTS = (
    "auth",
    "credential",
    "expires",
    "key",
    "secret",
    "sig",
    "token",
)


@dataclass(frozen=True, slots=True)
class SearchStep:
    query: str
    provider_status: Mapping[str, Mapping[str, Any]]
    result_urls: tuple[str, ...]
    error: str


@dataclass(frozen=True, slots=True)
class FetchStep:
    requested_url: str
    final_url: str
    title: str
    outcome: str
    renderer: str
    content_chars: int
    media_candidate_count: int


@dataclass(frozen=True, slots=True)
class TaskAnalysis:
    trace_path: Path
    task_label: str
    user_prompt: str
    searches: tuple[SearchStep, ...]
    fetches: tuple[FetchStep, ...]
    final_answer: str
    total_tokens: int | None
    assistant_records: int
    searched_urls: tuple[str, ...]
    fetched_success_urls: tuple[str, ...]
    cited_urls: tuple[str, ...]
    suspicious_flags: tuple[str, ...]
    data_warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def evidence_chain(self) -> tuple[int, int, int]:
        return (
            len(self.searched_urls),
            len(self.fetched_success_urls),
            len(self.cited_urls),
        )


def _load_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _unique_strings(values: Sequence[Any]) -> tuple[str, ...]:
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in result:
            result.append(text)
    return tuple(result)


def _result_urls(result: Mapping[str, Any]) -> tuple[str, ...]:
    values: list[Any] = []
    direct = result.get("result_urls")
    if isinstance(direct, list):
        values.extend(direct)
    results = result.get("results")
    if isinstance(results, list):
        values.extend(
            item.get("url")
            for item in results
            if isinstance(item, Mapping)
        )
    diagnostics = result.get("diagnostics")
    if isinstance(diagnostics, Mapping):
        candidates = diagnostics.get("candidates")
        if isinstance(candidates, list):
            values.extend(
                item.get("url")
                for item in candidates
                if isinstance(item, Mapping)
            )
    return _unique_strings(values)


def _provider_status(
    result: Mapping[str, Any],
) -> Mapping[str, Mapping[str, Any]]:
    raw = result.get("provider_status")
    if not isinstance(raw, Mapping):
        diagnostics = result.get("diagnostics")
        raw = (
            diagnostics.get("provider_status")
            if isinstance(diagnostics, Mapping)
            else None
        )
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(name): item
        for name, item in raw.items()
        if isinstance(item, Mapping)
    }


def _extract_usage(record: Mapping[str, Any]) -> tuple[int, int, int] | None:
    usage = _load_mapping(record.get("usage"))
    source = usage or record
    prompt = source.get("prompt_tokens", source.get("input_tokens"))
    completion = source.get(
        "completion_tokens",
        source.get("output_tokens"),
    )
    total = source.get("total_tokens")

    def as_count(value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    prompt_count = as_count(prompt)
    completion_count = as_count(completion)
    total_count = as_count(total)
    if total_count is None and (
        prompt_count is not None or completion_count is not None
    ):
        total_count = (prompt_count or 0) + (completion_count or 0)
    if total_count is None:
        return None
    return prompt_count or 0, completion_count or 0, total_count


def _trace_task_label(path: Path) -> str:
    if path.parent.name == ".harness-bench":
        return path.parent.parent.name or "task"
    if path.parent.parent.name == "harness_runs":
        return path.stem or "task"
    return path.parent.name or "task"


def _read_jsonl(path: Path) -> tuple[list[Mapping[str, Any]], list[str]]:
    records: list[Mapping[str, Any]] = []
    warnings: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return [], [f"无法读取 trace：{error}"]
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line)
        except json.JSONDecodeError as error:
            warnings.append(
                f"第 {line_number} 行不是有效 JSON：{error.msg}"
            )
            continue
        if not isinstance(value, Mapping):
            warnings.append(f"第 {line_number} 行不是 JSON 对象")
            continue
        records.append(value)
    return records, warnings


def analyze_trace(path: str | Path) -> TaskAnalysis:
    trace_path = Path(path).resolve()
    records, warnings = _read_jsonl(trace_path)
    searches: list[SearchStep] = []
    fetches: list[FetchStep] = []
    user_prompt = ""
    final_answer = ""
    assistant_records = 0
    usage_totals = [0, 0, 0]
    usage_found = False

    for record in records:
        role = str(record.get("role") or "")
        content = record.get("content")
        if role == "user" and not user_prompt:
            user_prompt = str(content or "")
        if role == "assistant":
            assistant_records += 1
            if not record.get("tool_calls") and isinstance(content, str):
                final_answer = content
            usage = _extract_usage(record)
            if usage is not None:
                usage_found = True
                for index, value in enumerate(usage):
                    usage_totals[index] += value
        if role != "tool":
            continue

        name = str(record.get("name") or "")
        arguments = _load_mapping(record.get("arguments"))
        result = _load_mapping(record.get("result"))
        if name == "web_search":
            query = str(
                result.get("query")
                or arguments.get("query")
                or ""
            ).strip()
            searches.append(
                SearchStep(
                    query=query,
                    provider_status=_provider_status(result),
                    result_urls=_result_urls(result),
                    error=str(result.get("error") or "").strip(),
                )
            )
        elif name == "web_fetch":
            requested_url = str(
                arguments.get("url")
                or result.get("url")
                or ""
            ).strip()
            final_url = str(
                result.get("final_url")
                or result.get("url")
                or requested_url
            ).strip()
            content_chars = result.get("content_chars")
            if not isinstance(content_chars, int) or isinstance(
                content_chars, bool
            ):
                raw_content = result.get("content")
                content_chars = (
                    len(raw_content.strip())
                    if isinstance(raw_content, str)
                    else 0
                )
            media_count = result.get("media_candidate_count")
            if not isinstance(media_count, int) or isinstance(
                media_count, bool
            ):
                assets = result.get("assets")
                media_count = len(assets) if isinstance(assets, list) else 0
            fetches.append(
                FetchStep(
                    requested_url=requested_url,
                    final_url=final_url,
                    title=str(result.get("title") or "").strip(),
                    outcome=str(result.get("outcome") or "").strip(),
                    renderer=str(result.get("renderer") or "static").strip(),
                    content_chars=max(0, content_chars),
                    media_candidate_count=max(0, media_count),
                )
            )

    searched_urls = _unique_strings(
        [url for step in searches for url in step.result_urls]
    )
    fetched_success_urls = _unique_strings(
        [
            step.final_url or step.requested_url
            for step in fetches
            if step.outcome in {"success", "media"}
        ]
    )
    cited_urls = extract_urls(final_answer)

    suspicious: list[str] = []
    if not fetches:
        suspicious.append("zero_fetch")
    if any(
        step.provider_status
        and all(
            str(status.get("status") or "") == "error"
            for status in step.provider_status.values()
            if str(status.get("status") or "") != "disabled"
        )
        and any(
            str(status.get("status") or "") != "disabled"
            for status in step.provider_status.values()
        )
        for step in searches
    ):
        suspicious.append("all_providers_failed")
    if not final_answer.strip():
        suspicious.append("empty_answer")
    if assistant_records == 0:
        suspicious.append("platform_model_not_called")

    if not user_prompt:
        warnings.append("未找到用户提示词")
    if any(step.error and not step.provider_status for step in searches):
        warnings.append("部分搜索失败，但 trace 没有 Provider 状态明细")
    if not usage_found:
        warnings.append("trace 未记录 token 用量")

    return TaskAnalysis(
        trace_path=trace_path,
        task_label=_trace_task_label(trace_path),
        user_prompt=user_prompt,
        searches=tuple(searches),
        fetches=tuple(fetches),
        final_answer=final_answer,
        total_tokens=usage_totals[2] if usage_found else None,
        assistant_records=assistant_records,
        searched_urls=searched_urls,
        fetched_success_urls=fetched_success_urls,
        cited_urls=cited_urls,
        suspicious_flags=tuple(suspicious),
        data_warnings=tuple(dict.fromkeys(warnings)),
    )


def _looks_like_trace(path: Path) -> bool:
    """Return True when ``path`` is a legacy or new per-task trace file."""
    if path.suffix != ".jsonl":
        return False
    if path.name == "trace.jsonl" and path.parent.name == ".harness-bench":
        return True
    # New per-task traces live under data/harness_runs/<run_dir>/<file>.jsonl
    parent = path.parent
    while parent != parent.parent:
        if parent.name == "harness_runs" and parent.parent.name == "data":
            return True
        parent = parent.parent
    return False


def discover_traces(
    inputs: Sequence[str | Path],
) -> tuple[list[Path], list[str]]:
    traces: list[Path] = []
    warnings: list[str] = []
    for value in inputs:
        path = Path(value).expanduser().resolve()
        if not path.exists():
            warnings.append(f"输入不存在：{path}")
            continue
        if path.is_file():
            if not _looks_like_trace(path):
                warnings.append(f"忽略非 trace 文件：{path}")
                continue
            traces.append(path)
            continue
        candidates = sorted(
            candidate.resolve()
            for candidate in path.rglob("*.jsonl")
            if _looks_like_trace(candidate)
        )
        if not candidates:
            warnings.append(f"目录中未找到 trace 文件：{path}")
            continue
        traces.extend(candidates)

    unique: list[Path] = []
    seen: set[Path] = set()
    for trace in traces:
        if trace in seen:
            continue
        seen.add(trace)
        unique.append(trace)
    return unique, warnings


def _clean_text(value: str) -> str:
    return _CONTROL_CHARS.sub("", value or "")


def _redact_url(value: str) -> str:
    text = _clean_text(value).strip()
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return text
    if not parts.netloc:
        return text

    hostname = parts.hostname or ""
    try:
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return text
    netloc = hostname + port
    query_pairs: list[tuple[str, str]] = []
    for name, query_value in urllib.parse.parse_qsl(
        parts.query,
        keep_blank_values=True,
    ):
        lowered = name.casefold()
        if any(part in lowered for part in _SENSITIVE_QUERY_PARTS):
            query_value = "[REDACTED]"
        query_pairs.append((name, query_value))
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            netloc,
            parts.path,
            urllib.parse.urlencode(query_pairs, doseq=True),
            parts.fragment,
        )
    )


def _cell(value: Any) -> str:
    text = " ".join(_clean_text(str(value or "")).split())
    return html.escape(text, quote=False).replace("|", "&#124;")


def _html_block(value: str) -> str:
    return f"<pre>{html.escape(_clean_text(value))}</pre>"


def _ratio(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator:.0%}" if denominator else "—"


def _provider_lines(analysis: TaskAnalysis) -> list[str]:
    totals: dict[str, dict[str, int]] = {}
    for step in analysis.searches:
        for name, status in step.provider_status.items():
            entry = totals.setdefault(
                name,
                {"calls": 0, "hits": 0},
            )
            entry["calls"] += 1
            count = status.get("count")
            if isinstance(count, int) and not isinstance(count, bool):
                entry["hits"] += max(0, count)
    if not totals:
        return ["- Provider 命中：无可用明细"]
    return [
        "- "
        + "；".join(
            f"{_cell(name)} {values['calls']} 次 / {values['hits']} 条"
            for name, values in sorted(totals.items())
        )
    ]


def _search_lines(analysis: TaskAnalysis) -> list[str]:
    if not analysis.searches:
        return ["1. 无 `web_search` 记录"]
    lines: list[str] = []
    for index, step in enumerate(analysis.searches, start=1):
        providers = []
        for name, status in sorted(step.provider_status.items()):
            provider_state = str(status.get("status") or "unknown")
            count = status.get("count", 0)
            error_type = str(status.get("error_type") or "").strip()
            label = f"{name}:{provider_state}({count})"
            if error_type:
                label += f"/{error_type}"
            providers.append(_cell(label))
        detail = "，".join(providers) if providers else "Provider 状态未知"
        error = (
            f"；错误：{_cell(step.error)}"
            if step.error
            else ""
        )
        lines.append(
            f"{index}. `{_cell(step.query) or '（空查询）'}` — "
            f"{detail}{error}"
        )
    return lines


def _fetch_lines(analysis: TaskAnalysis) -> list[str]:
    if not analysis.fetches:
        return ["1. 无 `web_fetch` 记录"]
    lines: list[str] = []
    for index, step in enumerate(analysis.fetches, start=1):
        requested = _redact_url(step.requested_url)
        final_url = _redact_url(step.final_url)
        title = _cell(step.title) or "（无标题）"
        line = (
            f"{index}. `{_cell(requested) or '（空 URL）'}` → "
            f"{title}；{_cell(step.outcome) or 'unknown'}；"
            f"{step.content_chars} 字符；renderer={_cell(step.renderer)}；"
            f"媒体候选 {step.media_candidate_count}"
        )
        if final_url and final_url != requested:
            line += f"；最终 URL `{_cell(final_url)}`"
        lines.append(line)
    return lines


def render_markdown(
    analyses: Sequence[TaskAnalysis],
    *,
    discovery_warnings: Sequence[str] = (),
) -> str:
    lines = [
        "# Harness Bench 轨迹分析",
        "",
        "只读分析：不调用模型、不联网、不修改 Agent。",
        "",
        "证据链口径：唯一搜索结果 URL → `outcome=success/media` 的抓取 URL → "
        "最终回答中提取的 URL。只统计展示，不作判定。",
        "",
        "## 汇总",
        "",
        "| 题目 | 搜索 | 抓取 | 成功抓取 | 证据链（搜索/抓取/引用） | "
        "Token | 可疑特征 |",
        "|---|---:|---:|---:|---|---:|---|",
    ]
    for analysis in analyses:
        searched, fetched, cited = analysis.evidence_chain
        tokens = (
            str(analysis.total_tokens)
            if analysis.total_tokens is not None
            else "未记录"
        )
        flags = "、".join(analysis.suspicious_flags) or "—"
        lines.append(
            f"| {_cell(analysis.task_label)} | {len(analysis.searches)} | "
            f"{len(analysis.fetches)} | {fetched} | "
            f"{searched} / {fetched} / {cited} | {tokens} | "
            f"{_cell(flags)} |"
        )

    all_warnings = list(discovery_warnings)
    for analysis in analyses:
        all_warnings.extend(
            f"{analysis.task_label}: {warning}"
            for warning in analysis.data_warnings
        )
    if all_warnings:
        lines.extend(["", "## 数据质量提示", ""])
        lines.extend(f"- {_cell(warning)}" for warning in all_warnings)

    for analysis in analyses:
        searched, fetched, cited = analysis.evidence_chain
        flags = "、".join(analysis.suspicious_flags) or "—"
        answer_preview = _clean_text(analysis.final_answer)[
            :ANSWER_PREVIEW_CHARS
        ]
        lines.extend(
            [
                "",
                f"## {_cell(analysis.task_label)}",
                "",
                f"- Trace：`{_cell(analysis.trace_path)}`",
                f"- 可疑特征：{_cell(flags)}",
                "- 证据链完整性："
                f"{searched} 个搜索 URL → {fetched} 个成功抓取 URL → "
                f"{cited} 个回答引用 URL"
                f"（搜索→抓取 {_ratio(fetched, searched)}，"
                f"抓取→引用 {_ratio(cited, fetched)}）",
                "",
                "### 用户提示词",
                "",
                _html_block(analysis.user_prompt or "（未记录）"),
                "",
                "### Provider 命中",
                "",
                *_provider_lines(analysis),
                "",
                "### 搜索词序列",
                "",
                *_search_lines(analysis),
                "",
                "### 抓取结果",
                "",
                *_fetch_lines(analysis),
                "",
                "### 最终回答前 200 字",
                "",
                _html_block(answer_preview or "（无回答内容）"),
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read Harness Bench trace.jsonl files and render a Markdown "
            "diagnostic report."
        )
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="trace.jsonl files, task working directories, or run directories",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write the report to this file instead of stdout",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    traces, warnings = discover_traces(args.inputs)
    if not traces:
        for warning in warnings:
            print(warning, file=sys.stderr)
        if not warnings:
            print("未找到 trace.jsonl", file=sys.stderr)
        return 1

    analyses = [analyze_trace(path) for path in traces]
    report = render_markdown(analyses, discovery_warnings=warnings)
    if args.output:
        output = args.output.expanduser().resolve()
        if any(output == trace for trace in traces):
            print("--output 不能覆盖输入 trace.jsonl", file=sys.stderr)
            return 2
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(report, encoding="utf-8")
        print(output)
    else:
        print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
