"""Per-request adaptive web research state with explicit safety limits."""

from __future__ import annotations

import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


@dataclass(frozen=True, slots=True)
class AgentLimits:
    """Central safety limits for one interactive turn.

    Soft budgets are advisory only. They never block a call; the model decides
    whether the evidence is sufficient. Only the hard limits below stop the
    research loop.
    """

    max_tool_rounds: int = 12
    max_web_searches: int = 6
    max_web_fetches: int = 6
    max_key_source_fetch_attempts: int = 3
    max_image_inspections: int = 1
    reserve_final_model_call: bool = False
    max_turn_seconds: float = 90.0
    soft_search_budget: int = 2
    soft_fetch_budget: int = 2
    min_valid_content_chars: int = 80


STOP_REASON_MESSAGES = {
    "model_finished": "模型结束检索并整理回答",
    "no_new_evidence": "连续两次没有新增有效来源或正文，停止检索",
    "max_searches": "达到本轮搜索调用安全上限",
    "max_fetches": "达到本轮抓取调用安全上限",
    "max_rounds": "达到本轮工具调用轮次安全上限",
    "reserved_final_answer": "达到工具轮次预算，保留最终回答调用",
    "rate_limited": "模型调用达到平台上限，使用已有工具结果收尾",
    "time_limit": "达到本轮检索时间安全上限",
    "model_unavailable": "模型不可用，使用已有检索结果摘要",
}
_TRACKING_QUERY_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
_PAGINATION_QUERY_KEYS = {"page", "p", "pag", "offset", "cursor", "start"}
_ARCHIVE_QUERY_KEYS = {"archive", "archived", "history", "historical"}
_DATE_QUERY_KEYS = {
    "date",
    "day",
    "end",
    "end_date",
    "from",
    "month",
    "since",
    "start_date",
    "to",
    "until",
    "year",
}
_PAGINATION_TEXT = re.compile(
    r"(?:第\s*\d+\s*页|下一页|上一页|翻页|分页|"
    r"\bpage\s*[=:\-]?\s*\d+\b|\bp\.\s*\d+\b)",
    re.IGNORECASE,
)
_ARCHIVE_TEXT = re.compile(
    r"(?:归档|存档|往期|历年|往年|旧版|老版本|"
    r"历史(?:页|页面|归档|存档|记录|版本|文章|列表|栏目|索引|导航)|"
    r"\barchives?\b|"
    r"\b(?:history|past)\s+(?:page|pages|archive|archives|records|list)\b|"
    r"back\s+issues?|\bchangelog\b)",
    re.IGNORECASE,
)
_DATE_NAV_TEXT = re.compile(
    r"(?:"
    r"(?:date|year|month|from|to|since|until|before|after)\s*[:=]\s*\d|"
    r"(?<!\d)(?:19|20)\d{2}\s*年|"
    r"(?<!\d)(?:19|20)\d{2}\s*[-/]\s*\d{1,2}\b|"
    r"(?:\bbefore|\bafter):\s*(?:19|20)\d{2}"
    r")",
    re.IGNORECASE,
)
_PAGE_PATH = re.compile(
    r"(?:^|/)(?:page|pages|p)(?:/|-)?\d+(?:/|$)",
    re.IGNORECASE,
)
_ARCHIVE_PATH = re.compile(
    r"(?:^|/)(?:archive|archives|history|past|timeline|yearbook|"
    r"changelog|releases)(?:/|$)",
    re.IGNORECASE,
)
_DATE_ENDING_PATH = re.compile(
    r"/(?:19|20)\d{2}(?:[/-](?:0?[1-9]|1[0-2])"
    r"(?:[/-](?:0?[1-9]|[12]\d|3[01]))?)?/?$"
)
_YEAR_MONTH_DAY = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*(?:年|[-/.])\s*"
    r"(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*日?(?!\d)"
)
_YEAR_MONTH = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*(?:年|[-/.])\s*(\d{1,2})\s*月?(?!\d)"
)
_YEAR_ONLY = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年?")
_SITE_QUERY = re.compile(r"\bsite:([^\s]+)", re.IGNORECASE)
_DOCUMENT_PATH = re.compile(
    r"(?:/(?:releases?|release-notes?|changelog|docs?|documentation|"
    r"downloads?|publications?|notices?|announcements?|archive|archives|"
    r"history|statistics?|reports?|data)(?:/|$)|"
    r"\.(?:txt|csv|json|xml)(?:$|\?))",
    re.IGNORECASE,
)
_OFFICIAL_TEXT = re.compile(
    r"(?:官方|公告|通告|通知|发布说明|版本说明|统计公报|年度报告|"
    r"release\s+notes?|official|changelog|documentation|历史归档|归档)",
    re.IGNORECASE,
)
_NON_OFFICIAL_TEXT = re.compile(
    r"(?:非官方|unofficial|rumou?r|传闻|百科|问答|论坛)",
    re.IGNORECASE,
)
_COMMUNITY_HOSTS = {
    "baike.baidu.com",
    "bilibili.com",
    "douyin.com",
    "weibo.com",
    "xiaohongshu.com",
    "zhihu.com",
}


def stop_reason_message(reason: str) -> str:
    return STOP_REASON_MESSAGES.get(reason, reason or "检索已停止")


def normalize_query(value: str) -> str:
    """Normalize a query for exact duplicate detection."""

    return " ".join(value.split()).casefold()


def normalize_research_url(value: str) -> str:
    """Normalize a URL for per-turn duplicate tracking."""

    try:
        parsed = urllib.parse.urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    if ":" in hostname:
        host = f"[{hostname}]"
    else:
        host = hostname
    default_port = 80 if scheme == "http" else 443
    netloc = host if port in {None, default_port} else f"{host}:{port}"
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query_pairs = [
        (name, value)
        for name, value in urllib.parse.parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if not name.casefold().startswith("utm_")
        and name.casefold() not in _TRACKING_QUERY_KEYS
    ]
    query = urllib.parse.urlencode(query_pairs, doseq=True)
    return urllib.parse.urlunsplit(
        (scheme, netloc, path, query, "")
    )


def _host_matches(hostname: str, suffix: str) -> bool:
    normalized = suffix.casefold().lstrip(".")
    return hostname == normalized or hostname.endswith("." + normalized)


def detect_navigation(value: str) -> str:
    """Classify pagination, archive/history, and date-navigation targets."""

    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        parsed = None

    if (
        parsed is not None
        and parsed.scheme.lower() in {"http", "https"}
        and parsed.netloc
    ):
        query_pairs = urllib.parse.parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        for name, raw_value in query_pairs:
            key = name.casefold()
            if key in _PAGINATION_QUERY_KEYS and raw_value.strip():
                return "pagination"
        if _PAGE_PATH.search(parsed.path):
            return "pagination"
        if _ARCHIVE_PATH.search(parsed.path):
            return "archive"
        for name, raw_value in query_pairs:
            key = name.casefold()
            if key in _ARCHIVE_QUERY_KEYS and raw_value.strip():
                return "archive"
            if key == "view" and raw_value.strip().casefold() in {
                "archive",
                "archives",
                "history",
            }:
                return "archive"
        path = parsed.path.rstrip("/").casefold()
        if _DATE_ENDING_PATH.search(path):
            return "date"
        if any(name.casefold() in _DATE_QUERY_KEYS for name, _ in query_pairs):
            return "date"
        return ""

    if _PAGINATION_TEXT.search(raw):
        return "pagination"
    if _ARCHIVE_TEXT.search(raw):
        return "archive"
    if (
        "历史" in raw
        and (
            "site:" in raw.casefold()
            or re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", raw)
        )
    ):
        return "archive"
    if _DATE_NAV_TEXT.search(raw):
        return "date"
    return ""


def extract_target_date(value: str) -> str:
    """Extract a normalized year, year-month, or full date from user text."""

    text = str(value or "")
    match = _YEAR_MONTH_DAY.search(text)
    if match:
        year, month, day = (int(part) for part in match.groups())
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    match = _YEAR_MONTH.search(text)
    if match:
        year, month = (int(part) for part in match.groups())
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
    match = _YEAR_ONLY.search(text)
    if match:
        return f"{int(match.group(1)):04d}"
    return ""


def _text_contains_target_date(text: str, target_date: str) -> bool:
    if not text or not target_date:
        return False
    parts = [int(part) for part in target_date.split("-")]
    if len(parts) == 3:
        year, month, day = parts
        pattern = (
            rf"(?<!\d){year}\s*(?:年|[-/.])\s*0?{month}"
            rf"\s*(?:月|[-/.])\s*0?{day}(?!\d)"
        )
    elif len(parts) == 2:
        year, month = parts
        pattern = (
            rf"(?<!\d){year}\s*(?:年|[-/.])\s*0?{month}(?!\d)"
        )
    else:
        year = parts[0]
        pattern = rf"(?<!\d){year}(?!\d)"
    return bool(re.search(pattern, text))


def _key_source_reason(
    item: Mapping[str, Any],
    url: str,
    query: str,
) -> str:
    tier = str(item.get("authority_tier") or "").strip().casefold()
    if tier in {"official", "trusted"}:
        return tier

    parsed = urllib.parse.urlsplit(url)
    hostname = (parsed.hostname or "").casefold()
    for match in _SITE_QUERY.finditer(query):
        site = match.group(1).strip().strip("'\"").casefold()
        if site and _host_matches(hostname, site):
            return "site_match"

    if _DOCUMENT_PATH.search(url):
        return "document"

    community = any(
        _host_matches(hostname, suffix) for suffix in _COMMUNITY_HOSTS
    )
    if community:
        return ""
    text = " ".join(
        (
            str(item.get("title") or ""),
            str(item.get("snippet") or ""),
        )
    )
    if _OFFICIAL_TEXT.search(text) and not _NON_OFFICIAL_TEXT.search(text):
        return "official_text"
    return ""


@dataclass
class WebResearchState:
    """Mutable state isolated to one user request."""

    limits: AgentLimits = field(default_factory=AgentLimits)
    goal: str = ""
    target_date: str = ""
    started_at: float = field(default_factory=time.monotonic)
    search_calls: int = 0
    fetch_calls: int = 0
    search_queries: list[str] = field(default_factory=list)
    attempted_urls: list[str] = field(default_factory=list)
    valid_content_count: int = 0
    valid_artifact_count: int = 0
    visual_evidence_count: int = 0
    image_inspection_calls: int = 0
    main_model_calls: int = 0
    vision_model_calls: int = 0
    search_result_count: int = 0
    search_no_result_count: int = 0
    search_failure_count: int = 0
    fetch_failure_count: int = 0
    no_new_evidence_streak: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = ""
    known_url_sources: dict[str, set[str]] = field(default_factory=dict)
    key_source_urls: dict[str, str] = field(default_factory=dict)
    image_candidate_urls: dict[str, str] = field(default_factory=dict)
    visual_evidence_urls: list[str] = field(default_factory=list)
    last_search_outcome: str = ""
    last_fetch_outcome: str = ""
    last_navigation_kind: str = ""
    last_target_date_present: bool | None = None
    tool_rounds_remaining: int | None = None
    _fetch_succeeded: set[str] = field(default_factory=set, repr=False)
    _inspected_image_urls: set[str] = field(
        default_factory=set,
        repr=False,
    )
    _search_keys: set[str] = field(default_factory=set, repr=False)
    _fetch_attempts: dict[str, int] = field(default_factory=dict, repr=False)
    _finished: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if not self.target_date and self.goal:
            self.target_date = extract_target_date(self.goal)

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def elapsed_ms(self) -> int:
        return int(self.elapsed_seconds() * 1000)

    def remaining_seconds(self) -> float:
        return max(0.0, self.limits.max_turn_seconds - self.elapsed_seconds())

    def time_exceeded(self) -> bool:
        return self.elapsed_seconds() >= self.limits.max_turn_seconds

    def search_limit_reason(self) -> str:
        if self.search_calls >= self.limits.max_web_searches:
            return "max_searches"
        return ""

    def fetch_limit_reason(self) -> str:
        if self.fetch_calls >= self.limits.max_web_fetches:
            return "max_fetches"
        return ""

    def is_duplicate_query(self, query: str) -> bool:
        return normalize_query(query) in self._search_keys

    def is_duplicate_url(self, url: str) -> bool:
        normalized = normalize_research_url(url)
        if not normalized:
            return False
        if normalized in self._fetch_succeeded:
            return True
        attempts = self._fetch_attempts.get(normalized, 0)
        if normalized in self.key_source_urls:
            return attempts >= max(
                1,
                self.limits.max_key_source_fetch_attempts,
            )
        return attempts >= 1

    def register_search(self, query: str) -> None:
        self.search_calls += 1
        self.search_queries.append(" ".join(query.split()))
        self._search_keys.add(normalize_query(query))

    def register_fetch(self, url: str) -> None:
        normalized = normalize_research_url(url)
        self.fetch_calls += 1
        self.attempted_urls.append(normalized or url.strip())
        if normalized:
            self._fetch_attempts[normalized] = (
                self._fetch_attempts.get(normalized, 0) + 1
            )

    def mark_fetch_succeeded(self, url: str) -> None:
        normalized = normalize_research_url(url)
        if normalized:
            self._fetch_succeeded.add(normalized)

    def register_model_call(self) -> None:
        self.main_model_calls += 1

    def register_vision_model_call(self) -> None:
        self.vision_model_calls += 1

    def total_model_calls(self) -> int:
        return self.main_model_calls + self.vision_model_calls

    def image_inspection_limit_reason(self, url: str) -> str:
        if self.image_inspection_calls >= max(
            1,
            self.limits.max_image_inspections,
        ):
            return "max_image_inspections"
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized and normalized in self._inspected_image_urls:
            return "duplicate_image"
        return ""

    def observe_image_candidate(self, url: str, source: str) -> None:
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized and normalized not in self.image_candidate_urls:
            self.image_candidate_urls[normalized] = source

    def register_image_inspection_attempt(self, url: str) -> None:
        self.image_inspection_calls += 1
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized:
            self._inspected_image_urls.add(normalized)

    def observe_image_inspection(
        self,
        *,
        ok: bool,
        url: str,
    ) -> None:
        if not ok:
            return
        self.visual_evidence_count += 1
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized and normalized not in self.visual_evidence_urls:
            self.visual_evidence_urls.append(normalized)

    def pending_key_source_urls(self) -> list[str]:
        """Return unread key sources that still have retry capacity."""

        max_attempts = max(1, self.limits.max_key_source_fetch_attempts)
        return [
            url
            for url in self.key_source_urls
            if url not in self._fetch_succeeded
            and self._fetch_attempts.get(url, 0) < max_attempts
        ]

    def fetch_reservation_reason(self, url: str) -> str:
        """Protect enough fetch slots to finish an unread key source."""

        pending = self.pending_key_source_urls()
        if not pending:
            return ""
        normalized = normalize_research_url(url) or url.strip()
        if normalized in pending:
            return ""
        remaining_slots = max(
            0,
            self.limits.max_web_fetches - self.fetch_calls,
        )
        if remaining_slots <= 0:
            return ""
        attempts = self._fetch_attempts.get(pending[0], 0)
        needed = min(
            remaining_slots,
            max(
                1,
                self.limits.max_key_source_fetch_attempts - attempts,
            ),
        )
        if remaining_slots <= needed:
            return (
                f"仅剩 {remaining_slots} 次抓取额度，需优先为关键来源"
                f" {pending[0]} 保留 {needed} 次尝试"
            )
        return ""

    def search_reservation_reason(
        self,
        query: str,
        *,
        tool_rounds_remaining: int | None = None,
    ) -> str:
        """Keep the last tool round available for an unread key source."""

        if detect_navigation(query):
            return ""
        pending = self.pending_key_source_urls()
        if not pending:
            return ""
        if tool_rounds_remaining is None:
            return ""
        if tool_rounds_remaining > 1:
            return ""
        return (
            "已找到尚未读取的关键来源；剩余工具轮次需预留给抓取，"
            f"请先调用 web_fetch 读取 {pending[0]}"
        )

    def observe_search_results(
        self,
        results: Iterable[Mapping[str, Any]],
        *,
        query: str = "",
    ) -> tuple[list[str], bool]:
        """Return new unique URLs and whether any source set changed."""

        new_urls: list[str] = []
        source_changed = False
        for item in results:
            if not isinstance(item, Mapping):
                continue
            url = normalize_research_url(str(item.get("url") or ""))
            if not url:
                continue
            key_reason = _key_source_reason(item, url, query)
            if key_reason and url not in self.key_source_urls:
                self.key_source_urls[url] = key_reason
            raw_sources = item.get("sources")
            if isinstance(raw_sources, list):
                sources = {
                    str(source)
                    for source in raw_sources
                    if isinstance(source, str) and source
                }
            else:
                source = item.get("source")
                sources = {str(source)} if source else set()
            previous = self.known_url_sources.get(url)
            if previous is None:
                self.known_url_sources[url] = set(sources)
                new_urls.append(url)
                continue
            added_sources = sources - previous
            if added_sources:
                previous.update(added_sources)
                source_changed = True
        return new_urls, source_changed

    def observe_search_outcome(
        self,
        *,
        ok: bool,
        result_count: int,
        navigation_kind: str = "",
    ) -> str:
        self.last_navigation_kind = navigation_kind
        if not ok:
            self.search_failure_count += 1
            outcome = "error"
        elif result_count > 0:
            self.search_result_count += result_count
            outcome = "results"
        else:
            self.search_no_result_count += 1
            outcome = "no_results"
        self.last_search_outcome = outcome
        return outcome

    def observe_fetch_result(
        self,
        content: str,
        *,
        ok: bool,
        error: str = "",
        artifact_valid: bool = False,
        navigation_kind: str = "",
    ) -> tuple[bool, bool, str]:
        """Return (valid_content, new_evidence, outcome)."""

        self.last_navigation_kind = navigation_kind
        if not ok:
            lowered = error.casefold()
            outcome = (
                "timeout"
                if "timeout" in lowered
                or "timed out" in lowered
                or "超时" in lowered
                else "error"
            )
            self.fetch_failure_count += 1
            self.last_fetch_outcome = outcome
            return False, False, outcome
        body = content.strip()
        if not body:
            if artifact_valid:
                self.valid_artifact_count += 1
                self.last_fetch_outcome = "media"
                return False, True, "media"
            self.fetch_failure_count += 1
            self.last_fetch_outcome = "empty"
            return False, False, "empty"
        if len(body) < self.limits.min_valid_content_chars:
            if artifact_valid:
                self.valid_artifact_count += 1
                self.last_fetch_outcome = "media"
                return False, True, "media"
            self.fetch_failure_count += 1
            self.last_fetch_outcome = "insufficient_body"
            return False, False, "insufficient_body"
        if artifact_valid:
            self.valid_artifact_count += 1
        self.valid_content_count += 1
        self.last_fetch_outcome = "success"
        return True, True, "success"

    def observe_target_date(
        self,
        content: str,
        *,
        readable: bool,
    ) -> bool | None:
        if not self.target_date or not readable:
            return None
        present = _text_contains_target_date(content, self.target_date)
        self.last_target_date_present = present
        return present

    def update_no_new_evidence(
        self,
        new_evidence: bool,
        *,
        navigation_kind: str = "",
        countable: bool = True,
    ) -> int:
        if new_evidence:
            self.no_new_evidence_streak = 0
        elif countable and not navigation_kind:
            self.no_new_evidence_streak += 1
        return self.no_new_evidence_streak

    def set_stop_reason(self, reason: str) -> None:
        if reason and not self.stop_reason:
            self.stop_reason = reason

    def next_step_number(self) -> int:
        return len(self.steps) + 1

    def append_step(self, step: dict[str, Any]) -> dict[str, Any]:
        step.setdefault("step", self.next_step_number())
        self.steps.append(step)
        return step

    def budget_context(self) -> dict[str, Any]:
        soft_reached = (
            self.search_calls >= self.limits.soft_search_budget
            or self.fetch_calls >= self.limits.soft_fetch_budget
        )
        pending_keys = self.pending_key_source_urls()
        guidance_parts: list[str] = []
        if self.no_new_evidence_streak:
            guidance_parts.append("上一次调用没有新增唯一来源或有效正文。")
        if pending_keys:
            guidance_parts.append(
                "已发现尚未读取的关键来源，优先使用 web_fetch："
                + "、".join(pending_keys[:2])
                + "。"
            )
        if self.last_search_outcome == "no_results":
            guidance_parts.append(
                "本次搜索正常返回但没有结果；这与“已有来源但抓取失败”"
                "不同。"
            )
        elif self.last_search_outcome == "error":
            guidance_parts.append(
                "本次搜索请求失败；这不是正常的搜索无结果。"
            )
        elif (
            self.known_url_sources
            and self.fetch_failure_count
            and self.last_fetch_outcome
            in {"error", "timeout", "empty", "insufficient_body"}
        ):
            guidance_parts.append(
                "已有候选来源但抓取失败；这不是搜索无结果，可换来源或"
                "重试关键来源。"
            )
        if self.target_date and self.last_target_date_present is False:
            guidance_parts.append(
                f"当前正文未出现目标日期 {self.target_date}；可转向历史页、"
                "归档页或日期限定搜索，这类导航不计入无新增证据。"
            )
        if self.last_navigation_kind:
            guidance_parts.append(
                "本次属于分页/历史/日期导航，不增加无新增证据计数。"
            )
        if soft_reached:
            guidance_parts.append(
                "已达到轻量阶段预算，但系统不会因此阻止调用。请自行评估："
                "已有证据是否足以回答；还缺什么关键证据；下一次调用预期"
                "带来什么新信息。只有在存在明确未验证的高价值来源，或"
                "需要调整查询时才继续。"
            )
        guidance = "".join(guidance_parts)
        return {
            "search_calls": self.search_calls,
            "fetch_calls": self.fetch_calls,
            "valid_content_count": self.valid_content_count,
            "valid_artifact_count": self.valid_artifact_count,
            "visual_evidence_count": self.visual_evidence_count,
            "image_inspection_calls": self.image_inspection_calls,
            "main_model_calls": self.main_model_calls,
            "vision_model_calls": self.vision_model_calls,
            "total_model_calls": self.total_model_calls(),
            "visual_evidence_urls": list(self.visual_evidence_urls[:3]),
            "image_candidate_count": len(self.image_candidate_urls),
            "unique_result_urls": len(self.known_url_sources),
            "key_sources_remaining": pending_keys[:3],
            "last_search_outcome": self.last_search_outcome,
            "last_fetch_outcome": self.last_fetch_outcome,
            "search_no_result_count": self.search_no_result_count,
            "search_failure_count": self.search_failure_count,
            "fetch_failure_count": self.fetch_failure_count,
            "last_navigation_kind": self.last_navigation_kind,
            "target_date": self.target_date,
            "target_date_present": self.last_target_date_present,
            "tool_rounds_remaining": self.tool_rounds_remaining,
            "no_new_evidence_streak": self.no_new_evidence_streak,
            "soft_budget_reached": soft_reached,
            "remaining_seconds": int(self.remaining_seconds()),
            "guidance": guidance,
        }

    def finish_step(self, reason: str, message: str = "") -> dict[str, Any]:
        self.set_stop_reason(reason)
        if self._finished:
            for step in reversed(self.steps):
                if step.get("type") == "stop":
                    return step
        step = self.append_step(
            {
                "type": "stop",
                "stop_reason": reason or self.stop_reason,
                "message": message or stop_reason_message(reason),
                "search_calls": self.search_calls,
                "fetch_calls": self.fetch_calls,
                "valid_content_count": self.valid_content_count,
                "valid_artifact_count": self.valid_artifact_count,
                "visual_evidence_count": self.visual_evidence_count,
                "image_inspection_calls": self.image_inspection_calls,
                "vision_model_calls": self.vision_model_calls,
                "no_new_evidence_streak": self.no_new_evidence_streak,
                "elapsed_ms": self.elapsed_ms(),
            }
        )
        self._finished = True
        return step

    def trace(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(step) for step in self.steps)
