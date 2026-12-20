"""Presentation-neutral research trace and session history helpers."""

from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

PROVIDER_LABELS = {
    "tavily": "Tavily",
    "deepseek": "DeepSeek",
    "bing": "Bing",
}
_OUTCOME_LABELS = {
    "success": "成功",
    "empty": "空正文",
    "insufficient_body": "正文不足",
    "error": "失败",
    "timeout": "超时",
    "media": "已验证媒体",
}
_BLOCKED_LABELS = {
    "duplicate_query": "重复查询",
    "duplicate_url": "重复链接",
    "round_search_limit": "本轮搜索上限",
    "max_searches": "搜索次数上限",
    "max_fetches": "抓取次数上限",
    "max_rounds": "工具轮次上限",
    "time_limit": "时间上限",
    "no_new_evidence": "连续无新增有效信息",
    "reserve_fetch": "为关键来源保留抓取",
    "max_image_inspections": "图片读取次数上限",
    "duplicate_image": "重复图片",
    "image_not_relevant": "图片与问题无关",
    "body_available": "正文已可回答",
    "image_model_budget": "保留最终回答预算",
    "invalid_image_url": "图片地址无效",
    "invalid_question": "图片问题无效",
}
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://)?[^)]+\)")
_MARKDOWN_CODE_FENCE = re.compile(r"```[^\n]*|```")
_MARKDOWN_HEADING = re.compile(r"(?<!\w)#{1,6}\s+")
_MARKDOWN_LIST = re.compile(r"(?m)^\s*(?:[-+*]|\d+[.)])\s+")
_MARKDOWN_EMPHASIS = re.compile(r"[*_`~]+")
_URL_PATTERN = re.compile(r"https?://\S+")
_SENTENCE_END = re.compile(r"[。！？!?]")
_WHITESPACE = re.compile(r"\s+")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MARKDOWN_ESCAPE_CHARS = ("\\", "`", "*", "_", "[", "]", "(", ")", "#", "|", "~", "!")


def _plain(value: Any) -> str:
    text = _CONTROL_CHARS.sub("", str(value or ""))
    return _WHITESPACE.sub(" ", text).strip()


def _short(value: Any, limit: int) -> str:
    text = _plain(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _steps(trace: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    if not trace:
        return []
    return [step for step in trace if isinstance(step, Mapping)]


def has_web_research(trace: Iterable[Mapping[str, Any]] | None) -> bool:
    return any(
        step.get("type") in {"web_search", "web_fetch", "inspect_image"}
        for step in _steps(trace)
    )


def _stop_step(trace: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for step in reversed(trace):
        if step.get("type") == "stop":
            return step
    return None


def _valid_content_count(trace: list[Mapping[str, Any]]) -> int:
    stop = _stop_step(trace)
    if stop is not None and isinstance(stop.get("valid_content_count"), int):
        return int(stop["valid_content_count"])
    return sum(
        1
        for step in trace
        if step.get("type") == "web_fetch"
        and step.get("valid_content") is True
    )


def _visual_evidence_count(trace: list[Mapping[str, Any]]) -> int:
    stop = _stop_step(trace)
    if stop is not None and isinstance(
        stop.get("visual_evidence_count"),
        int,
    ):
        return int(stop["visual_evidence_count"])
    return sum(
        1
        for step in trace
        if step.get("type") == "inspect_image"
        and step.get("outcome") == "success"
    )


def _elapsed_ms(trace: list[Mapping[str, Any]]) -> int:
    stop = _stop_step(trace)
    if stop is not None and isinstance(stop.get("elapsed_ms"), (int, float)):
        return max(0, int(stop["elapsed_ms"]))
    values = [
        int(step.get("elapsed_ms", 0))
        for step in trace
        if isinstance(step.get("elapsed_ms"), (int, float))
    ]
    return max(values, default=0)


def _elapsed_text(trace: list[Mapping[str, Any]]) -> str:
    seconds = _elapsed_ms(trace) / 1000
    if seconds >= 10:
        return f"{seconds:.1f}".rstrip("0").rstrip(".") + " 秒"
    return f"{seconds:.1f}".rstrip("0").rstrip(".") + " 秒"


def _provider_names(step: Mapping[str, Any]) -> list[str]:
    statuses = step.get("provider_status")
    if not isinstance(statuses, Mapping):
        return []
    names: list[str] = []
    for key, label in PROVIDER_LABELS.items():
        status = statuses.get(key)
        if not isinstance(status, Mapping):
            continue
        if status.get("status") != "success":
            continue
        count = status.get("count", 0)
        if isinstance(count, int) and count <= 0:
            continue
        names.append(label)
    return names


def _blocked_label(step: Mapping[str, Any]) -> str:
    code = str(step.get("blocked") or "")
    return _BLOCKED_LABELS.get(code, "已跳过")


def _search_result_label(step: Mapping[str, Any]) -> str:
    if step.get("blocked"):
        return _blocked_label(step)

    deduped = step.get("deduped_count")
    new_urls = step.get("new_unique_urls")
    if (
        isinstance(deduped, int)
        and not isinstance(deduped, bool)
        and deduped > 0
    ) or (
        isinstance(new_urls, int)
        and not isinstance(new_urls, bool)
        and new_urls > 0
    ):
        return "成功"

    statuses = step.get("provider_status")
    provider_values: list[Mapping[str, Any]] = []
    error_types: list[str] = []
    if isinstance(statuses, Mapping):
        for status in statuses.values():
            if not isinstance(status, Mapping):
                continue
            provider_values.append(status)
            if status.get("status") == "error":
                error_types.append(
                    str(status.get("error_type") or "").casefold()
                )
        if any(
            status.get("status") == "success"
            and isinstance(status.get("count"), int)
            and not isinstance(status.get("count"), bool)
            and int(status["count"]) > 0
            for status in provider_values
        ):
            return "成功"
        if (
            provider_values
            and len(error_types) == len(provider_values)
            and all(value == "timeout" for value in error_types)
        ):
            return "超时"

    diagnostics = step.get("diagnostics")
    if (
        isinstance(diagnostics, Mapping)
        and str(diagnostics.get("error") or "").strip()
    ):
        return "失败"
    return "无结果"


def compact_step_line(step: Mapping[str, Any]) -> str:
    """Render one concise live-research step without internal diagnostics."""

    step_type = step.get("type")
    number = step.get("step", "?")
    if step_type == "web_search":
        query = _short(step.get("query"), 100)
        return (
            f"[{number}] 搜索 “{query}” · "
            f"{_search_result_label(step)}"
        )
    if step_type == "web_fetch":
        title = _short(step.get("title"), 70)
        url = _short(step.get("final_url") or step.get("url"), 100)
        label = title or url or "未命名页面"
        if step.get("blocked"):
            outcome = _blocked_label(step)
        else:
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "失败",
            )
        return f"[{number}] 读取《{label}》 · {outcome}"
    if step_type == "inspect_image":
        url = _short(
            step.get("final_url") or step.get("url"),
            100,
        )
        label = url or "未命名图片"
        if step.get("blocked"):
            outcome = _blocked_label(step)
        else:
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "失败",
            )
        return f"[{number}] 理解图片《{label}》 · {outcome}"
    return ""


def trace_summary(
    trace: Iterable[Mapping[str, Any]] | None,
    *,
    hint: str = "输入 /trace 查看检索过程。",
) -> str:
    steps = _steps(trace)
    if not has_web_research(steps):
        return ""
    valid = _valid_content_count(steps)
    visual = _visual_evidence_count(steps)
    elapsed = _elapsed_text(steps)
    if valid and visual:
        summary = (
            f"检索完成：阅读 {valid} 篇正文 · 理解 {visual} 张图片"
            f" · 用时 {elapsed}。"
        )
    elif valid:
        summary = f"检索完成：阅读 {valid} 篇正文 · 用时 {elapsed}。"
    elif visual:
        summary = (
            f"检索完成：理解 {visual} 张图片 · 用时 {elapsed}。"
        )
    else:
        summary = f"检索完成：未获得有效正文 · 用时 {elapsed}。"
    if hint:
        summary += f" {hint}"
    return summary


def trace_lines(trace: Iterable[Mapping[str, Any]] | None) -> list[str]:
    steps = _steps(trace)
    if not has_web_research(steps):
        return []
    lines: list[str] = []
    for step in steps:
        step_type = step.get("type")
        number = step.get("step", "?")
        if step_type == "web_search":
            query = _short(step.get("query"), 100)
            if step.get("blocked"):
                lines.append(
                    f"[{number}] 搜索 “{query}” · "
                    f"{_blocked_label(step)}"
                )
                continue
            providers = " / ".join(_provider_names(step)) or "无"
            lines.append(
                f"[{number}] 搜索 “{query}” · 来源：{providers}"
            )
        elif step_type == "web_fetch":
            title = _short(step.get("title"), 70)
            url = _short(step.get("final_url") or step.get("url"), 120)
            label = title or url or "未命名页面"
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "未知",
            )
            if step.get("blocked"):
                lines.append(
                    f"[{number}] 读取《{label}》 · "
                    f"{_blocked_label(step)}"
                )
                continue
            detail = f"[{number}] 读取《{label}》 · {outcome}"
            if step.get("outcome") == "success":
                detail += f" · 正文 {step.get('content_chars', 0)} 字"
                if step.get("truncated"):
                    detail += "（已截断）"
            renderer = str(step.get("renderer") or "")
            if renderer == "playwright":
                detail += " · 浏览器渲染"
            elif renderer == "static":
                detail += " · 静态抓取"
            media_count = step.get("media_candidate_count")
            if isinstance(media_count, int) and media_count > 0:
                detail += f" · 媒体候选 {media_count} 个"
            verified_count = step.get("verified_media_count")
            if isinstance(verified_count, int) and verified_count > 0:
                detail += f" · 已验证媒体 {verified_count} 个"
            lines.append(detail)
            if url:
                lines.append(f"    链接：{url}")
        elif step_type == "inspect_image":
            url = _short(
                step.get("final_url") or step.get("url"),
                120,
            )
            if step.get("blocked"):
                lines.append(
                    f"[{number}] 理解图片《{url or '未命名图片'}》 · "
                    f"{_blocked_label(step)}"
                )
                continue
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "未知",
            )
            detail = (
                f"[{number}] 理解图片《{url or '未命名图片'}》 · "
                f"{outcome}"
            )
            confidence = step.get("confidence")
            if isinstance(confidence, (int, float)):
                detail += f" · 置信度 {float(confidence):.2f}"
            error = str(step.get("error") or "").strip()
            if error:
                detail += f" · {_short(error, 100)}"
            lines.append(detail)
            if url:
                lines.append(f"    图片：{url}")
        elif step_type == "stop":
            lines.append(
                f"停止：{_short(step.get('message'), 120)}"
                f" · 总耗时 {_elapsed_text([step])}"
            )
    return lines


def _markdown_text(value: Any) -> str:
    text = html.escape(_plain(value), quote=False)
    for character in _MARKDOWN_ESCAPE_CHARS:
        text = text.replace(character, "\\" + character)
    return text


def _safe_url(value: Any) -> str:
    raw = str(value or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return urllib.parse.quote(
        raw,
        safe=":/?#[]@!$&'*+,;=%",
    )


def trace_markdown(trace: Iterable[Mapping[str, Any]] | None) -> str:
    steps = _steps(trace)
    if not has_web_research(steps):
        return "暂无检索过程"
    lines: list[str] = ["### 检索过程", ""]
    for step in steps:
        step_type = step.get("type")
        number = step.get("step", "?")
        if step_type == "web_search":
            query = _markdown_text(step.get("query"))
            if step.get("blocked"):
                lines.append(
                    f"{number}. **搜索** “{query}” · "
                    f"{_blocked_label(step)}"
                )
                continue
            providers = " / ".join(_provider_names(step)) or "无"
            lines.append(
                f"{number}. **搜索** “{query}” · 来源：{providers}"
            )
        elif step_type == "web_fetch":
            title = _markdown_text(step.get("title")) or "未命名页面"
            url = _safe_url(step.get("final_url") or step.get("url"))
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "未知",
            )
            if step.get("blocked"):
                lines.append(
                    f"{number}. **读取** {title} · "
                    f"{_blocked_label(step)}"
                )
                continue
            if url:
                page = f"[{title}]({url})"
            else:
                page = title
            detail = f"{number}. **读取** {page} · {outcome}"
            if step.get("outcome") == "success":
                detail += f" · 正文 {step.get('content_chars', 0)} 字"
                if step.get("truncated"):
                    detail += "（已截断）"
            renderer = str(step.get("renderer") or "")
            if renderer == "playwright":
                detail += " · 浏览器渲染"
            elif renderer == "static":
                detail += " · 静态抓取"
            media_count = step.get("media_candidate_count")
            if isinstance(media_count, int) and media_count > 0:
                detail += f" · 媒体候选 {media_count} 个"
            verified_count = step.get("verified_media_count")
            if isinstance(verified_count, int) and verified_count > 0:
                detail += f" · 已验证媒体 {verified_count} 个"
            if not url:
                detail += " · （链接不可用）"
            lines.append(detail)
            if url:
                lines.append(f"   - 链接：{_short(url, 80)}")
        elif step_type == "inspect_image":
            url = _safe_url(
                step.get("final_url") or step.get("url")
            )
            label = _short(url, 80) or "未命名图片"
            if step.get("blocked"):
                lines.append(
                    f"{number}. **理解图片** {label} · "
                    f"{_blocked_label(step)}"
                )
                continue
            outcome = _OUTCOME_LABELS.get(
                str(step.get("outcome") or ""),
                "未知",
            )
            detail = f"{number}. **理解图片** {label} · {outcome}"
            confidence = step.get("confidence")
            if isinstance(confidence, (int, float)):
                detail += f" · 置信度 {float(confidence):.2f}"
            error = str(step.get("error") or "").strip()
            if error:
                detail += f" · {_markdown_text(_short(error, 100))}"
            lines.append(detail)
        elif step_type == "stop":
            message = _markdown_text(step.get("message"))
            lines.append("")
            lines.append(
                f"> 停止：{message} · 总耗时 {_elapsed_text([step])}"
            )
    return "\n".join(lines).strip() + "\n"


def answer_preview(text: Any, limit: int = 60) -> str:
    raw = _CONTROL_CHARS.sub("", str(text or ""))
    raw = _MARKDOWN_LINK.sub(r"\1", raw)
    raw = _MARKDOWN_CODE_FENCE.sub(" ", raw)
    raw = _MARKDOWN_HEADING.sub("", raw)
    raw = _MARKDOWN_LIST.sub("", raw)
    raw = raw.replace("```", " ")
    raw = _MARKDOWN_EMPHASIS.sub("", raw)
    raw = _URL_PATTERN.sub("", raw)
    raw = raw.replace("|", " ")
    raw = re.sub(r"\s*-{3,}\s*", " ", raw)
    cleaned = _WHITESPACE.sub(" ", raw).strip()
    if not cleaned:
        return "（无回答内容）"

    sentence = ""
    start = 0
    for match in _SENTENCE_END.finditer(cleaned):
        candidate = cleaned[start : match.end()].strip()
        if candidate:
            sentence = candidate
            break
        start = match.end()
    if not sentence:
        sentence = cleaned[start:].strip() or cleaned

    if len(sentence) <= limit:
        return sentence
    return sentence[: max(0, limit - 1)].rstrip() + "…"


@dataclass
class SessionState:
    """In-memory CLI session history and last Web research trace."""

    max_history: int = 15
    history: list[tuple[str, str]] = field(default_factory=list)
    last_trace: tuple[Mapping[str, Any], ...] = ()

    def record_turn(
        self,
        user_text: str,
        final_text: str,
        research_trace: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        question = user_text.strip()
        if not question:
            return
        self.history.append((question, final_text))
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history :]
        steps = _steps(research_trace)
        if has_web_research(steps):
            self.last_trace = tuple(steps)

    def trace_lines(self) -> list[str]:
        if not self.last_trace:
            return ["暂无检索过程"]
        return trace_lines(self.last_trace)

    def trace_markdown(self) -> str:
        if not self.last_trace:
            return "暂无检索过程"
        return trace_markdown(self.last_trace)

    def trace_step(self, number: int) -> tuple[list[str], int]:
        steps = [
            step
            for step in _steps(self.last_trace)
            if step.get("type") in {"web_search", "web_fetch"}
        ]
        selected = [step for step in steps if step.get("step") == number]
        if not selected:
            return [], len(steps)
        return trace_lines(selected), len(steps)

    def history_lines(self) -> list[str]:
        if not self.history:
            return ["暂无历史对话"]
        entries = self.history[-self.max_history :]
        lines = [f"最近 {len(entries)} 组问答（从旧到新）："]
        for index, (question, answer) in enumerate(entries, start=1):
            lines.append(
                f"[{index}] 用户：{_short(question, 80) or '（空输入）'}"
            )
            lines.append(f"    答：{answer_preview(answer)}")
        return lines
