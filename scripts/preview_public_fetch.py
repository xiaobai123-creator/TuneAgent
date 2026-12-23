#!/usr/bin/env python3
"""Read-only public-web fetch preview; never submits benchmark results."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from _bootstrap import ensure_project_root_on_path

PROJECT_ROOT = ensure_project_root_on_path()

from tuneagent.agent.image_inspect import inspect_image_evidence
from tuneagent.agent.llm_client import (
    LLMClient,
    load_model_configs,
)
from tuneagent.agent.research import detect_navigation
from tuneagent.platforms.firecrawl_fetch import (
    FIRECRAWL_KEY_ENV,
    firecrawl_public_status,
    redact_sensitive_text,
)
from tuneagent.platforms.web_fetch import (
    DEFAULT_MAX_CHARS,
    fetch_deadline_context,
    fetch_web_safe,
)
from tuneagent.platforms.web_auth import current_web_auth_config

LOCKED_MODEL_ID = "deepseek-flash"
DEFAULT_MAX_PAGES = 3
MAX_PREVIEW_CHARS = 500


@dataclass(frozen=True, slots=True)
class PreviewTarget:
    label: str
    url: str
    fields: tuple[str, ...] = ()


DEFAULT_TARGETS: tuple[PreviewTarget, ...] = (
    PreviewTarget(
        label="fastai-adamw-article",
        url=(
            "https://www.fast.ai/posts/"
            "2018-07-02-adam-weight-decay.html"
        ),
        fields=(
            "AdamW",
            "weight decay",
            "super-convergence",
            "compare_acc.png",
        ),
    ),
    PreviewTarget(
        label="youtube-ourisland",
        url="https://www.youtube.com/@ourislandTAIWAN/videos",
        fields=("ourislandTAIWAN", "videos"),
    ),
    PreviewTarget(
        label="doves-guide-tower",
        url="https://dove.cccbr.org.uk/tower/10180",
        fields=("tower",),
    ),
    PreviewTarget(
        label="firecrawl-public-docs",
        url="https://docs.firecrawl.dev/",
        fields=("Firecrawl",),
    ),
)

_HTTP_STATUS = re.compile(r"\bHTTP(?:\s+Error)?\s+(\d{3})\b", re.IGNORECASE)
_DATE_VALUE = re.compile(
    r"(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*"
    r"(\d{1,2})(?:日)?(?!\d)"
)
_EN_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_EN_DATE_DAY_FIRST = re.compile(
    r"(?<!\d)(\d{1,2})\s+"
    r"(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(\d{4})",
    re.IGNORECASE,
)
_EN_DATE_MONTH_FIRST = re.compile(
    r"\b(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+"
    r"(\d{1,2}),?\s+(\d{4})",
    re.IGNORECASE,
)


def _redaction_secrets() -> tuple[str, ...]:
    values: list[str] = []
    for name in (
        "FIRECRAWL_API_KEY",
        "DEEPSEEK_API_KEY",
        "TAVILY_API_KEY",
        "TUNEAGENT_HARNESS_TEMP_KEY",
        "WEIBO_COOKIE",
        "DOUYIN_COOKIE",
        "ZHIHU_COOKIE",
        "XIAOHONGSHU_COOKIE",
        "BILIBILI_COOKIE",
        "KUAISHOU_COOKIE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        value = os.getenv(name, "").strip()
        if value and value not in values:
            values.append(value)
    return tuple(values)


def _safe_text(value: Any, *, limit: int = MAX_PREVIEW_CHARS) -> str:
    return redact_sensitive_text(
        value,
        secrets=_redaction_secrets(),
        max_chars=limit,
    )


def _error_type(error: str) -> str:
    text = str(error or "")
    if not text:
        return ""
    if "WebAccessBoundaryError" in text or (
        "登录" in text and "访问权限" in text
    ):
        return "access_boundary"
    if "WebFetchDeadlineError" in text or "时间安全上限" in text:
        return "deadline"
    if "timeout" in text.casefold() or "超时" in text:
        return "timeout"
    status = _HTTP_STATUS.search(text)
    if status:
        return f"http_{status.group(1)}"
    if "不支持的网页类型" in text or "Firecrawl 返回不支持的网页类型" in text:
        return "unsupported_content_type"
    if "无法解析网页域名" in text or "DNS" in text:
        return "dns"
    if "Firecrawl 后备失败" in text:
        return "fetch_fallback_failed"
    if "拒绝访问" in text:
        return "blocked_address"
    if "HTTPError" in text:
        return "http_error"
    return "fetch_error"


def _field_presence(
    result: Mapping[str, Any] | None,
    fields: tuple[str, ...],
) -> dict[str, bool]:
    if result is None:
        return {field: False for field in fields}
    searchable = " ".join(
        (
            str(result.get("title") or ""),
            str(result.get("content") or ""),
            " ".join(
                str(asset.get("url") or "")
                for asset in result.get("assets") or ()
                if isinstance(asset, Mapping)
            ),
        )
    ).casefold()
    return {
        field: field.casefold() in searchable
        for field in fields
    }


def _fetch_preview_target(
    url: str,
    *,
    max_chars: int,
    timeout_seconds: float,
) -> tuple[dict[str, Any] | None, str, int]:
    started = time.perf_counter()
    result: dict[str, Any] | None = None
    error = ""
    try:
        with fetch_deadline_context(
            time.monotonic() + max(0.5, timeout_seconds)
        ):
            result, error = fetch_web_safe(
                url,
                max_chars=max_chars,
            )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return result, error, elapsed_ms


def _preview_record(
    target: PreviewTarget,
    *,
    result: dict[str, Any] | None,
    error: str,
    elapsed_ms: int,
) -> dict[str, Any]:
    content = str(result.get("content") or "") if result else ""
    metadata = result.get("metadata") if result else {}
    firecrawl_diag = (
        metadata.get("firecrawl_fallback")
        if isinstance(metadata, Mapping)
        else ""
    )
    evidence_source = (
        metadata.get("evidence_source")
        if isinstance(metadata, Mapping)
        else None
    )
    evidence = (
        dict(evidence_source)
        if isinstance(evidence_source, Mapping)
        else {}
    )
    page_links = _result_page_links(result)
    return {
        "label": target.label,
        "url": target.url,
        "ok": result is not None,
        "renderer": str(result.get("renderer") or "") if result else "",
        "source_class": str(evidence.get("class") or ""),
        "source_tier": evidence.get("tier"),
        "source_label": str(evidence.get("label") or ""),
        "transport": str(evidence.get("transport") or ""),
        "access_mode": str(evidence.get("access_mode") or ""),
        "auth_profile": str(evidence.get("auth_profile") or ""),
        "error_type": _error_type(error),
        "error": _safe_text(error),
        "content_chars": len(content),
        "target_fields": _field_presence(result, target.fields),
        "image_candidate_count": (
            len(result.get("assets") or ())
            if result
            else 0
        ),
        "navigation_link_count": len(page_links),
        "firecrawl_fallback": str(firecrawl_diag or ""),
        "elapsed_ms": elapsed_ms,
    }


def preview_one(
    target: PreviewTarget,
    *,
    max_chars: int,
    timeout_seconds: float,
) -> dict[str, Any]:
    result, error, elapsed_ms = _fetch_preview_target(
        target.url,
        max_chars=max_chars,
        timeout_seconds=timeout_seconds,
    )
    return _preview_record(
        target,
        result=result,
        error=error,
        elapsed_ms=elapsed_ms,
    )


def _page_host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""


def _result_page_links(
    result: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    if result is None:
        return []
    raw = result.get("links")
    if not isinstance(raw, list):
        metadata = result.get("metadata")
        raw = (
            metadata.get("page_links")
            if isinstance(metadata, Mapping)
            else []
        )
    return [
        item for item in raw or () if isinstance(item, Mapping)
    ]


def _url_page_number(url: str) -> int | None:
    parsed = urllib.parse.urlsplit(url)
    for key, value in urllib.parse.parse_qsl(
        parsed.query,
        keep_blank_values=False,
    ):
        if key.casefold() in {
            "page",
            "p",
            "pag",
            "offset",
            "cursor",
            "start",
        }:
            try:
                return int(value)
            except ValueError:
                continue
    path_match = re.search(
        r"(?:^|/)(?:(?:page|pages|p)(?:/|-)?|"
        r"(?:index|list|news)[_-])(\d+)(?:/|\.s?html?$|$)",
        parsed.path,
        re.IGNORECASE,
    )
    return int(path_match.group(1)) if path_match else None


def _next_pagination_url(
    current_url: str,
    links: list[Mapping[str, Any]],
    visited: set[str],
) -> str:
    current_host = _page_host(current_url)
    candidates: list[tuple[int, str]] = []
    current_page = _url_page_number(current_url)
    current_page_zero_based = current_page if current_page is not None else 0
    for link in links:
        if not isinstance(link, Mapping):
            continue
        url = str(link.get("url") or "").strip()
        text = str(link.get("text") or "").strip()
        if (
            not url
            or url in visited
            or _page_host(url) != current_host
        ):
            continue
        if detect_navigation(url) != "pagination" and (
            detect_navigation(text) != "pagination"
        ):
            continue
        candidate_page = _url_page_number(url)
        if candidate_page is not None and (
            candidate_page == current_page_zero_based
        ):
            continue
        text_folded = text.casefold()
        if any(
            marker in text_folded
            for marker in ("current page", "当前页")
        ):
            continue
        priority = 2
        if any(
            marker in text.casefold()
            for marker in ("下一页", "下页", "next", ">")
        ) or (
            candidate_page is not None
            and candidate_page == current_page_zero_based + 1
        ):
            priority = 0
        candidates.append((priority, url))
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1] if candidates else ""


def _count_month_dates(content: str, month: str) -> int:
    year, month_number = (int(part) for part in month.split("-"))
    values = str(content or "")
    count = sum(
        1
        for match in _DATE_VALUE.finditer(values)
        if int(match.group(1)) == year
        and int(match.group(2)) == month_number
    )
    count += sum(
        1
        for match in _EN_DATE_DAY_FIRST.finditer(values)
        if int(match.group(3)) == year
        and _EN_MONTHS[match.group(2).casefold()] == month_number
    )
    count += sum(
        1
        for match in _EN_DATE_MONTH_FIRST.finditer(values)
        if int(match.group(3)) == year
        and _EN_MONTHS[match.group(1).casefold()] == month_number
    )
    return count


def preview_pagination(
    *,
    start_url: str,
    month: str,
    max_chars: int,
    timeout_seconds: float,
    max_pages: int,
) -> dict[str, Any]:
    """Follow only real pagination links and count dated visible occurrences."""

    started = time.perf_counter()
    visited: set[str] = set()
    current_url = start_url
    pages: list[dict[str, Any]] = []
    occurrences = 0
    while current_url and len(pages) < max(1, max_pages):
        if current_url in visited:
            return {
                "label": "pagination",
                "url": current_url,
                "ok": False,
                "error_type": "pagination_loop",
                "error": "分页链接形成循环，已停止",
                "pages_read": len(pages),
                "pages": pages,
                "target_month": month,
                "target_month_occurrences": occurrences,
                "elapsed_ms": int(
                    (time.perf_counter() - started) * 1000
                ),
            }
        visited.add(current_url)
        page_target = PreviewTarget(
            label=f"pagination-page-{len(pages) + 1}",
            url=current_url,
        )
        fetched, error, elapsed_ms = _fetch_preview_target(
            current_url,
            max_chars=max_chars,
            timeout_seconds=timeout_seconds,
        )
        record = _preview_record(
            page_target,
            result=fetched,
            error=error,
            elapsed_ms=elapsed_ms,
        )
        if fetched is None:
            pages.append(record)
            break
        content = str(fetched.get("content") or "")
        page_occurrences = _count_month_dates(content, month)
        record["target_month_occurrences"] = page_occurrences
        pages.append(record)
        occurrences += page_occurrences
        if occurrences and page_occurrences == 0:
            break
        current_url = _next_pagination_url(
            current_url,
            _result_page_links(fetched),
            visited,
        )
    return {
        "label": "pagination",
        "url": start_url,
        "ok": bool(pages and all(page["ok"] for page in pages)),
        "error_type": (
            ""
            if pages and all(page["ok"] for page in pages)
            else pages[-1]["error_type"] if pages else "fetch_error"
        ),
        "error": pages[-1]["error"] if pages else "",
        "pages_read": len(pages),
        "pages": pages,
        "target_month": month,
        "target_month_occurrences": occurrences,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


def _build_locked_vision_client() -> LLMClient | None:
    configs = load_model_configs(
        PROJECT_ROOT / "config" / "llm_models.toml"
    )
    locked = next(
        (
            config
            for config in configs
            if config.model == LOCKED_MODEL_ID
        ),
        None,
    )
    if locked is None:
        return None
    client = LLMClient([locked])
    return client if client.has_any_api_key() else None


def preview_vision(
    *,
    image_url: str,
    question: str,
) -> dict[str, Any]:
    client = _build_locked_vision_client()
    if client is None:
        return {
            "url": image_url,
            "attempted": False,
            "ok": False,
            "error_type": "missing_locked_model_key",
            "error": (
                f"未配置 {LOCKED_MODEL_ID} 所需环境变量，未调用视觉模型"
            ),
        }
    started = time.perf_counter()
    result = inspect_image_evidence(
        url=image_url,
        question=question,
        vision_client=client,
    )
    return {
        "url": image_url,
        "attempted": True,
        "ok": result.get("ok") is True,
        "model": str(result.get("model") or LOCKED_MODEL_ID),
        "confidence": result.get("confidence"),
        "answer": _safe_text(result.get("answer"), limit=2000),
        "error_type": "" if result.get("ok") is True else "vision_error",
        "error": _safe_text(result.get("error")),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "只读公开网页抓取预检；输出诊断字段，不保存凭据，"
            "不创建 Harness Bench 成绩。"
        )
    )
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        help="自定义公开 URL；可重复。指定后不运行默认能力目标。",
    )
    parser.add_argument(
        "--label",
        default="custom",
        help="自定义 URL 的标签。",
    )
    parser.add_argument(
        "--expect",
        action="append",
        default=[],
        help="在自定义正文/标题/媒体 URL 中检查的字段；可重复。",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
    )
    parser.add_argument(
        "--pagination-url",
        help="分页预检起始 URL；只跟随页面真实分页链接。",
    )
    parser.add_argument(
        "--month",
        help="分页预检目标月份，例如 2026-03。",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
    )
    parser.add_argument(
        "--vision-url",
        help="可选：只对该公开图片调用现有 deepseek-flash 视觉能力。",
    )
    parser.add_argument(
        "--vision-question",
        default="读取图片中实际可见的关键信息。",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.url:
        targets = [
            PreviewTarget(
                label=args.label,
                url=url,
                fields=tuple(args.expect),
            )
            for url in args.url
        ]
    elif args.pagination_url or args.vision_url:
        targets = []
    else:
        targets = list(DEFAULT_TARGETS)
    output: dict[str, Any] = {
        "read_only": True,
        "benchmark_submitted": False,
        "firecrawl": firecrawl_public_status(),
        "web_auth": current_web_auth_config().public_status(),
        "fetches": [
            preview_one(
                target,
                max_chars=max(1, min(args.max_chars, 50000)),
                timeout_seconds=max(0.5, args.timeout),
            )
            for target in targets
        ],
    }
    if args.pagination_url:
        if not args.month or not re.fullmatch(r"\d{4}-\d{2}", args.month):
            raise ValueError(
                "--pagination-url 需要同时提供 --month YYYY-MM"
            )
        output["pagination"] = preview_pagination(
            start_url=args.pagination_url,
            month=args.month,
            max_chars=max(1, min(args.max_chars, 50000)),
            timeout_seconds=max(0.5, args.timeout),
            max_pages=max(1, min(args.max_pages, 5)),
        )
    if args.vision_url:
        output["vision"] = preview_vision(
            image_url=args.vision_url,
            question=args.vision_question,
        )
    sys.stdout.write(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
