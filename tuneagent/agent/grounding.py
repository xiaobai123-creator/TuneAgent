"""Deterministic URL and evidence-claim grounding checks."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from tuneagent.agent.research import normalize_research_url

_MARKDOWN_URL = re.compile(
    r"\[[^\]\n]*\]\(\s*<?(https?://[^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)",
    re.IGNORECASE,
)
_ANGLE_URL = re.compile(r"<(https?://[^>\s]+)>", re.IGNORECASE)
_BARE_URL = re.compile(
    r"https?://[^\s<>\[\]()（）`*、，。；：！？“”‘’\"']+",
    re.IGNORECASE,
)
_BODY_CLAIM = re.compile(
    r"(?:已(?:经)?阅读|已(?:经)?读取(?:了)?(?:网页|页面|原文)?正文|"
    r"正文(?:已|已经)?(?:确认|核实)|原文(?:已|已经)?(?:确认|核实))"
)


def _normalize_url(value: Any) -> str:
    text = str(value or "").strip().rstrip(
        ".,;:!?，。；：！？）)]}`*\"'“”‘’"
    )
    return normalize_research_url(text)


def extract_urls(final_text: str) -> tuple[str, ...]:
    """Extract unique normalized HTTP(S) URLs from a model answer."""

    if not isinstance(final_text, str) or not final_text:
        return ()
    urls: list[str] = []
    for pattern in (_MARKDOWN_URL, _ANGLE_URL, _BARE_URL):
        for match in pattern.finditer(final_text):
            value = (
                match.group(1)
                if match.lastindex is not None
                else match.group(0)
            )
            normalized = _normalize_url(value)
            if normalized and normalized not in urls:
                urls.append(normalized)
    return tuple(urls)


def _trace_urls(trace: Iterable[Mapping[str, Any]] | None) -> set[str]:
    urls: set[str] = set()
    if not trace:
        return urls
    for step in trace:
        if not isinstance(step, Mapping):
            continue
        step_type = step.get("type")
        if step_type == "web_search":
            for value in step.get("result_urls") or ():
                normalized = _normalize_url(value)
                if normalized:
                    urls.add(normalized)
            diagnostics = step.get("diagnostics")
            candidates = (
                diagnostics.get("candidates")
                if isinstance(diagnostics, Mapping)
                else None
            )
            if isinstance(candidates, list):
                for item in candidates:
                    if not isinstance(item, Mapping):
                        continue
                    normalized = _normalize_url(item.get("url"))
                    if normalized:
                        urls.add(normalized)
        elif step_type == "web_fetch":
            for key in ("final_url", "url"):
                normalized = _normalize_url(step.get(key))
                if normalized:
                    urls.add(normalized)
            for value in step.get("asset_urls") or ():
                normalized = _normalize_url(value)
                if normalized:
                    urls.add(normalized)
        elif step_type == "inspect_image":
            if step.get("outcome") != "success":
                continue
            for key in ("final_url", "url"):
                normalized = _normalize_url(step.get(key))
                if normalized:
                    urls.add(normalized)
    return urls


def collect_tool_urls(
    trace: Iterable[Mapping[str, Any]] | None,
    user_text: str,
    previous_urls: Iterable[str] = (),
) -> set[str]:
    """Collect URLs grounded by tools in this turn or earlier in the session."""

    urls = _trace_urls(trace)
    for value in previous_urls:
        normalized = _normalize_url(value)
        if normalized:
            urls.add(normalized)
    if isinstance(user_text, str):
        for match in _BARE_URL.finditer(user_text):
            normalized = _normalize_url(match.group(0))
            if normalized:
                urls.add(normalized)
    return urls


def valid_content_count_from_trace(
    trace: Iterable[Mapping[str, Any]] | None,
) -> int:
    """Read the final valid-body count from a research trace."""

    steps = list(trace or ())
    for step in reversed(steps):
        if not isinstance(step, Mapping) or step.get("type") != "stop":
            continue
        value = step.get("valid_content_count")
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)
    return sum(
        1
        for step in steps
        if isinstance(step, Mapping)
        and step.get("type") == "web_fetch"
        and step.get("valid_content") is True
    )


def check_grounded(
    final_text: str,
    trace: Iterable[Mapping[str, Any]] | None,
    user_text: str,
    *,
    previous_urls: Iterable[str] = (),
    valid_content_count: int | None = None,
) -> tuple[str, ...]:
    """Return stable violation descriptions for an answer."""

    allowed = collect_tool_urls(trace, user_text, previous_urls)
    violations: list[str] = []
    for url in extract_urls(final_text):
        if url not in allowed:
            violations.append(f"ungrounded_url: {url}")
    valid_count = (
        valid_content_count
        if isinstance(valid_content_count, int)
        and not isinstance(valid_content_count, bool)
        else valid_content_count_from_trace(trace)
    )
    if valid_count <= 0:
        match = _BODY_CLAIM.search(final_text or "")
        if match:
            violations.append(
                "unsupported_body_claim: "
                f"valid_content_count=0，但回答声称“{match.group(0)}”"
            )
    return tuple(violations)
