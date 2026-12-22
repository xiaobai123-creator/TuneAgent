"""Deterministic URL and evidence-claim grounding checks."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from tuneagent.agent.research import normalize_research_url

_URL_WITH_BALANCED_PARENS = (
    r"(?:[^()\s<>]|\([^()\s<>]*\))+"
)
_MARKDOWN_URL = re.compile(
    r"\[[^\]\n]*\]\(\s*<?"
    + r"(https?://"
    + _URL_WITH_BALANCED_PARENS
    + r")>?(?:\s+[\"'][^\"']*[\"'])?\s*\)",
    re.IGNORECASE,
)
_ANGLE_URL = re.compile(r"<(https?://[^>\s]+)>", re.IGNORECASE)
_BARE_URL_CHAR = r"[^\s<>\[\]()（）`*、，。；：！？“”‘’\"']"
_BARE_URL = re.compile(
    r"https?://(?:"
    + _BARE_URL_CHAR
    + r"|\([^\s<>()（）`*、，。；：！？“”‘’\"']*\))+",
    re.IGNORECASE,
)
_BODY_CLAIM = re.compile(
    r"(?:已(?:经)?阅读|已(?:经)?读取(?:了)?(?:网页|页面|原文)?正文|"
    r"正文(?:已|已经)?(?:确认|核实)|原文(?:已|已经)?(?:确认|核实))"
)
_BODY_CLAIM_NEGATION = re.compile(
    r"(?:未|没有|尚未|并未|未能|无法|不能|不可|并非|不是|不)"
    r"(?:能|曾|经|从|在|对|直接|实际)?[^。；;，,\n]{0,6}$"
)


def _normalize_url(value: Any) -> str:
    variants = _normalize_url_variants(value)
    return variants[0] if variants else ""


def _trim_url_trailing_punctuation(value: str) -> str:
    text = value.strip()
    while text and text[-1] in ".,;:!?，。；：！？}]}`*\"'“”‘’":
        text = text[:-1].rstrip()
    for opening, closing in (("(", ")"), ("（", "）")):
        while (
            text.endswith(closing)
            and text.count(opening) < text.count(closing)
        ):
            text = text[:-1].rstrip()
    return text


def _normalize_url_variants(value: Any) -> tuple[str, ...]:
    text = _trim_url_trailing_punctuation(str(value or ""))
    if not text:
        return ()
    stripped = normalize_research_url(text)
    if not stripped:
        return ()
    raw_query = normalize_research_url(text, strip_tracking=False)
    variants: list[str] = []
    for candidate in (stripped, raw_query):
        if not candidate:
            continue
        if candidate not in variants:
            variants.append(candidate)
        parsed = urlsplit(candidate)
        if parsed.scheme in {"http", "https"}:
            alternate = "https" if parsed.scheme == "http" else "http"
            changed = urlunsplit(
                (
                    alternate,
                    parsed.netloc,
                    parsed.path,
                    parsed.query,
                    "",
                )
            )
            if changed not in variants:
                variants.append(changed)
    return tuple(variants)


def _add_url_variants(target: set[str], value: Any) -> None:
    target.update(_normalize_url_variants(value))


def _extract_url_groups(
    final_text: str,
) -> tuple[tuple[str, set[str]], ...]:
    if not isinstance(final_text, str) or not final_text:
        return ()
    groups: list[tuple[str, set[str]]] = []
    seen: set[str] = set()
    markdown_spans = [
        (match.start(), match.end())
        for match in _MARKDOWN_URL.finditer(final_text)
    ]
    for pattern in (_MARKDOWN_URL, _ANGLE_URL, _BARE_URL):
        for match in pattern.finditer(final_text):
            if pattern is _BARE_URL and any(
                start <= match.start() and match.end() <= end
                for start, end in markdown_spans
            ):
                continue
            value = (
                match.group(1)
                if match.lastindex is not None
                else match.group(0)
            )
            variants = _normalize_url_variants(value)
            if not variants:
                continue
            display = variants[0]
            if display in seen:
                continue
            seen.add(display)
            groups.append((display, set(variants)))
    return tuple(groups)


def extract_urls(final_text: str) -> tuple[str, ...]:
    """Extract unique normalized HTTP(S) URLs from a model answer."""

    return tuple(display for display, _variants in _extract_url_groups(final_text))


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
                _add_url_variants(urls, value)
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
                    _add_url_variants(urls, item.get("url"))
        elif step_type == "web_fetch":
            for key in ("final_url", "url"):
                _add_url_variants(urls, step.get(key))
            for value in step.get("asset_urls") or ():
                _add_url_variants(urls, value)
            for item in step.get("page_links") or ():
                if isinstance(item, Mapping):
                    _add_url_variants(urls, item.get("url"))
        elif step_type == "inspect_image":
            if step.get("outcome") != "success":
                continue
            for key in ("final_url", "url"):
                _add_url_variants(urls, step.get(key))
    return urls


def collect_tool_urls(
    trace: Iterable[Mapping[str, Any]] | None,
    user_text: str,
    previous_urls: Iterable[str] = (),
) -> set[str]:
    """Collect URLs grounded by tools in this turn or earlier in the session."""

    urls = _trace_urls(trace)
    for value in previous_urls:
        _add_url_variants(urls, value)
    if isinstance(user_text, str):
        for match in _BARE_URL.finditer(user_text):
            _add_url_variants(urls, match.group(0))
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
    for display, variants in _extract_url_groups(final_text):
        if variants.isdisjoint(allowed):
            violations.append(f"ungrounded_url: {display}")
    valid_count = (
        valid_content_count
        if isinstance(valid_content_count, int)
        and not isinstance(valid_content_count, bool)
        else valid_content_count_from_trace(trace)
    )
    if valid_count <= 0:
        match = _first_unsupported_body_claim(final_text or "")
        if match:
            violations.append(
                "unsupported_body_claim: "
                f"valid_content_count=0，但回答声称“{match.group(0)}”"
            )
    return tuple(violations)


def _first_unsupported_body_claim(text: str) -> re.Match[str] | None:
    for match in _BODY_CLAIM.finditer(text):
        prefix = text[max(0, match.start() - 24) : match.start()]
        if _BODY_CLAIM_NEGATION.search(prefix):
            continue
        return match
    return None
