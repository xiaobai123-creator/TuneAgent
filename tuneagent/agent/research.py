"""Per-request adaptive web research state with explicit safety limits."""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from tuneagent.evidence import (
    SOURCE_LABELS,
    SOURCE_TIERS,
    classify_evidence_source,
    search_snippet_evidence,
)


@dataclass(frozen=True, slots=True)
class AgentLimits:
    """Central safety limits for one interactive turn.

    Soft budgets are advisory only. They never block a call; the model decides
    whether the evidence is sufficient. Only the hard limits below stop the
    research loop.
    """

    max_tool_rounds: int = 12
    max_web_searches: int = 6
    max_web_searches_per_round: int | None = None
    max_web_fetches: int = 6
    max_key_source_fetch_attempts: int = 3
    max_parallel_fetches: int = 3
    fetch_domain_interval_seconds: float = 0.25
    max_image_inspections: int = 1
    reserve_final_model_call: bool = False
    max_turn_seconds: float = 90.0
    # End-to-end deadline policy. ``max_turn_seconds`` bounds the research/tool
    # phase; when a hard deadline is supplied by the caller, the effective
    # research cutoff is also capped at ``hard_deadline - final_reserve_seconds``
    # so model finalization, grounding correction, and output writing have a
    # guaranteed window before the platform kills the task.
    final_reserve_seconds: float = 0.0
    finalization_timeout_seconds: float = 25.0
    grounding_timeout_seconds: float = 15.0
    min_finalization_seconds: float = 8.0
    min_grounding_seconds: float = 18.0
    min_research_tool_seconds: float = 0.0
    max_fetch_seconds: float | None = None
    host_failure_threshold: int = 2
    host_circuit_cooldown_seconds: float = 120.0
    soft_search_budget: int = 2
    soft_fetch_budget: int = 2
    min_valid_content_chars: int = 80


@dataclass(slots=True)
class ResearchFetchTask:
    """One deterministic, bounded public-page fetch task."""

    task_id: str
    url: str
    normalized_url: str
    provenance: str
    relevant: bool = True
    execution_mode: str = "single"
    batch_size: int = 1
    cache_hit: bool = False
    status: str = "queued"
    content_status: str = ""
    final_url: str = ""
    renderer: str = ""
    content_chars: int = 0
    evidence_summary: dict[str, Any] = field(default_factory=dict)
    image_candidates: list[str] = field(default_factory=list)
    navigation_links: list[dict[str, str]] = field(default_factory=list)
    failure_reason: str = ""
    source_class: str = "third_party"
    source_tier: int = 4
    source_label: str = SOURCE_LABELS["third_party"]
    transport: str = "static"
    access_mode: str = "anonymous"
    auth_profile: str = ""

    def to_trace(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "url": self.url,
            "normalized_url": self.normalized_url,
            "provenance": self.provenance,
            "goal_relevant": self.relevant,
            "execution_mode": self.execution_mode,
            "batch_size": self.batch_size,
            "cache_hit": self.cache_hit,
            "status": self.status,
            "content_status": self.content_status,
            "final_url": self.final_url,
            "renderer": self.renderer,
            "content_chars": self.content_chars,
            "evidence_summary": dict(self.evidence_summary),
            "image_candidates": list(self.image_candidates),
            "navigation_links": list(self.navigation_links),
            "failure_reason": self.failure_reason,
            "source_class": self.source_class,
            "source_tier": self.source_tier,
            "source_label": self.source_label,
            "transport": self.transport,
            "access_mode": self.access_mode,
            "auth_profile": self.auth_profile,
        }


class DomainRateLimiter:
    """Serialize request starts per host without blocking other domains."""

    def __init__(
        self,
        min_interval_seconds: float,
        *,
        clock: Any = time.monotonic,
        sleep: Any = time.sleep,
    ) -> None:
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._clock = clock
        self._sleep = sleep
        self._guard = threading.Lock()
        self._domain_locks: dict[str, threading.Lock] = {}
        self._last_started: dict[str, float] = {}

    def _lock_for(self, hostname: str) -> threading.Lock:
        with self._guard:
            lock = self._domain_locks.get(hostname)
            if lock is None:
                lock = threading.Lock()
                self._domain_locks[hostname] = lock
            return lock

    def wait(
        self,
        hostname: str,
        *,
        deadline_monotonic: float | None = None,
    ) -> float:
        """Wait until this host may start another request.

        Returns the actual waited duration. Raises TimeoutError when waiting
        would cross the caller's research deadline.
        """

        host = (hostname or "").strip().casefold() or "invalid"
        lock = self._lock_for(host)
        with lock:
            now = float(self._clock())
            if deadline_monotonic is not None and now >= deadline_monotonic:
                raise TimeoutError("已达到本轮检索时间安全上限")
            earliest = (
                self._last_started.get(host, float("-inf"))
                + self.min_interval_seconds
            )
            delay = max(0.0, earliest - now)
            if delay > 0:
                if (
                    deadline_monotonic is not None
                    and now + delay >= deadline_monotonic
                ):
                    raise TimeoutError("等待单域名限速会超过本轮时间上限")
                self._sleep(delay)
                now = float(self._clock())
            if deadline_monotonic is not None and now >= deadline_monotonic:
                raise TimeoutError("已达到本轮检索时间安全上限")
            self._last_started[host] = now
            return delay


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
_TRACKING_QUERY_KEYS = {
    "fbclid",
    "fromid",
    "frommodule",
    "froms",
    "fromtitle",
    "gclid",
    "lemmafrom",
    "lemmaidfrom",
    "mc_cid",
    "mc_eid",
    "spmid",
    "structureclickid",
    "structureid",
    "structureitemid",
    "trk",
}
_SEMANTIC_QUERY_TOKEN = re.compile(
    r"[a-z0-9][a-z0-9_.-]*|[\u4e00-\u9fff]+"
)
_SEMANTIC_QUERY_FILLER = {
    "current",
    "info",
    "information",
    "latest",
    "link",
    "news",
    "official",
    "page",
    "result",
    "search",
    "site",
    "web",
    "官方",
    "官网",
    "信息",
    "最新",
    "查询",
    "查找",
    "搜索",
    "资料",
    "链接",
    "网页",
}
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
    r"(?:第\s*\d+\s*页|下一页|上一页|下页|尾页|末页|翻页|分页|"
    r"\b(?:next|previous|prev)\s+page\b|"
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
    r"(?:^|/)(?:(?:page|pages|p)(?:/|-)?\d+(?:/|$)|"
    r"(?:index|list|news)[_-]?\d+\.s?html?$)",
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
    "kuaishou.com",
    "weibo.com",
    "xiaohongshu.com",
    "zhihu.com",
}
_SOCIAL_POST_HOSTS = {
    "bilibili.com",
    "kuaishou.com",
    "mp.weixin.qq.com",
    "weibo.cn",
    "weibo.com",
    "xhslink.com",
    "xiaohongshu.com",
}
_RANKING_LIST_GOAL = re.compile(
    r"(?:互动榜|榜单|排行(?:榜)?|"
    r"前\s*(?:\d+|[一二三四五六七八九十]+)\s*名|"
    r"排名(?:第\s*(?:\d+|[一二三四五六七八九十]+)|"
    r"前\s*(?:\d+|[一二三四五六七八九十]+))|"
    r"\btop\s*\d+\b)",
    re.IGNORECASE,
)
_RANKING_LIST_BODY = re.compile(
    r"(?:^\s*(?:[1-9]\d?[.、)）]|[一二三四五六七八九十]+[、.）)])\s*\S+|"
    r"(?:第\s*(?:\d+|[一二三四五六七八九十]+)\s*名|"
    r"排名\s*(?:\d+|[一二三四五六七八九十]+))\s*[:：]?\s*"
    r"[^\s，。；,;]{2,}|"
    r"\btop\s*\d+\s*[:：]\s*\S+)",
    re.IGNORECASE | re.MULTILINE,
)
_DECORATIVE_IMAGE_TOKEN = re.compile(
    r"(?:^|[/_.-])(?:avatar|userpic|profile[-_]?(?:pic|photo)?|"
    r"favicon|logo|sprite|emoji|badge)(?:[/_.-]|$)|"
    r"/crop\.\d|"
    r"/default/|"
    r"(?:头像|用户头像|个人头像|网站标志|站点图标)",
    re.IGNORECASE,
)
_GOAL_HANDLE = re.compile(
    r"(?<![A-Za-z0-9_])@([A-Za-z0-9][A-Za-z0-9_.-]{1,63})"
)
_GOAL_QUOTED = re.compile(
    r"[「《“\"]([^」》”\"\n]{2,80})[」》”\"]"
)
_GOAL_DOMAIN = re.compile(
    r"(?i)(?<![A-Za-z0-9@.-])(?:https?://)?"
    r"((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r"(?=$|[\s/:?#,，。；;！!？?）)\]])"
)
_GOAL_UPPERCASE = re.compile(
    r"(?<![A-Za-z0-9])([A-Z][A-Z0-9_.-]{1,})(?![A-Za-z0-9])"
)
_GOAL_TITLE_RUN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"((?:[A-Z][A-Za-z0-9'’-]+\s+){1,4}"
    r"[A-Z][A-Za-z0-9'’-]+)"
    r"(?![A-Za-z0-9])"
)
_GOAL_ANCHOR_STOPWORDS = {
    "a",
    "an",
    "and",
    "at",
    "by",
    "current",
    "find",
    "first",
    "five",
    "for",
    "from",
    "how",
    "http",
    "https",
    "in",
    "latest",
    "list",
    "new",
    "of",
    "official",
    "on",
    "or",
    "please",
    "rank",
    "ranking",
    "search",
    "show",
    "site",
    "tell",
    "the",
    "to",
    "top",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "www",
}


def stop_reason_message(reason: str) -> str:
    return STOP_REASON_MESSAGES.get(reason, reason or "检索已停止")


def normalize_query(value: str) -> str:
    """Normalize a query for exact duplicate detection."""

    return " ".join(value.split()).casefold()


def _search_semantic_tokens(value: str) -> set[str]:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.replace("'", "").replace("’", "")
    tokens: set[str] = set()
    for match in _SEMANTIC_QUERY_TOKEN.finditer(text):
        part = match.group(0).strip("._-")
        if not part:
            continue
        if re.search(r"[\u4e00-\u9fff]", part):
            if len(part) <= 2:
                tokens.add(part)
            else:
                tokens.update(
                    part[index : index + 2]
                    for index in range(len(part) - 1)
                )
        elif part not in _SEMANTIC_QUERY_FILLER:
            tokens.add(part)
    return tokens


def _queries_semantically_duplicate(left: str, right: str) -> bool:
    left_normalized = normalize_query(left)
    right_normalized = normalize_query(right)
    if not left_normalized or not right_normalized:
        return False
    if left_normalized == right_normalized:
        return True
    left_tokens = _search_semantic_tokens(left)
    right_tokens = _search_semantic_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    if left_tokens == right_tokens:
        return True
    union = left_tokens | right_tokens
    if not union:
        return False
    return len(left_tokens & right_tokens) / len(union) >= 0.8


def _is_tracking_query_pair(name: str, value: str) -> bool:
    key = name.casefold()
    if key.startswith("utm_") or key in _TRACKING_QUERY_KEYS:
        return True
    return key == "source" and value.casefold().startswith("post_page")


def normalize_research_url(
    value: str,
    *,
    strip_tracking: bool = True,
) -> str:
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
        if not strip_tracking
        or not _is_tracking_query_pair(name, value)
    ]
    query = urllib.parse.urlencode(query_pairs, doseq=True)
    return urllib.parse.urlunsplit(
        (scheme, netloc, path, query, "")
    )


def _host_matches(hostname: str, suffix: str) -> bool:
    normalized = suffix.casefold().lstrip(".")
    return hostname == normalized or hostname.endswith("." + normalized)


def is_social_post_url(value: str) -> bool:
    """Return whether a URL belongs to a social-post platform."""

    try:
        hostname = (
            urllib.parse.urlsplit(str(value or "").strip()).hostname or ""
        ).rstrip(".").casefold()
    except ValueError:
        return False
    return bool(hostname) and any(
        _host_matches(hostname, suffix)
        for suffix in _SOCIAL_POST_HOSTS
    )


def _body_contains_ranking_list(content: str) -> bool:
    return bool(_RANKING_LIST_BODY.search(str(content or "")))


def _is_decorative_image(url: str, title: str = "") -> bool:
    text = f"{url or ''} {title or ''}".strip()
    return bool(text and _DECORATIVE_IMAGE_TOKEN.search(text))


def _normalize_anchor_text(value: Any) -> str:
    text = str(value or "").replace("’", "'").replace("‘", "'")
    text = text.casefold()
    text = re.sub(r"['`]", "", text)
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
    return " ".join(text.split())


def _normalize_anchor_host(value: Any) -> str:
    host = str(value or "").strip().rstrip(".").casefold()
    return host[4:] if host.startswith("www.") else host


@dataclass(frozen=True, slots=True)
class _GoalAnchors:
    phrases: tuple[str, ...] = ()
    handles: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()

    @property
    def has_any(self) -> bool:
        return bool(self.phrases or self.handles or self.domains)


def _extract_goal_anchors(goal: str) -> _GoalAnchors:
    """Extract generic named-entity anchors from a user goal."""

    text = str(goal or "")
    phrases: list[str] = []
    handles: list[str] = []
    domains: list[str] = []

    def add_phrase(value: str) -> None:
        normalized = _normalize_anchor_text(value)
        if len(normalized) >= 2 and normalized not in phrases:
            phrases.append(normalized)

    for match in _GOAL_HANDLE.finditer(text):
        handle = match.group(1).strip(".-").casefold()
        if handle and handle not in handles:
            handles.append(handle)

    for match in _GOAL_QUOTED.finditer(text):
        add_phrase(match.group(1))

    for match in _GOAL_DOMAIN.finditer(text):
        domain = _normalize_anchor_host(match.group(1))
        if domain and domain not in domains:
            domains.append(domain)

    for match in _GOAL_UPPERCASE.finditer(text):
        token = match.group(1).casefold().strip("._-")
        if token in _GOAL_ANCHOR_STOPWORDS or len(token) < 2:
            continue
        add_phrase(token)

    for match in _GOAL_TITLE_RUN.finditer(text):
        tokens = [
            token
            for token in match.group(1).split()
            if _normalize_anchor_text(token) not in _GOAL_ANCHOR_STOPWORDS
        ]
        for size in range(len(tokens), 1, -1):
            for start in range(0, len(tokens) - size + 1):
                add_phrase(" ".join(tokens[start : start + size]))

    return _GoalAnchors(
        phrases=tuple(phrases),
        handles=tuple(handles),
        domains=tuple(domains),
    )


def _phrase_in_anchor_text(phrase: str, text: str) -> bool:
    if not phrase or not text:
        return False
    if re.fullmatch(r"[0-9a-z ]+", phrase):
        pattern = (
            rf"(?<![0-9a-z]){re.escape(phrase)}(?![0-9a-z])"
        )
        return bool(re.search(pattern, text))
    return phrase in text


def _goal_anchors_match_result(
    anchors: _GoalAnchors,
    *,
    title: str,
    snippet: str,
    hostname: str,
) -> bool:
    if not anchors.has_any:
        return True
    host = _normalize_anchor_host(hostname)
    text = _normalize_anchor_text(" ".join((title, snippet, host)))
    for domain in anchors.domains:
        if _host_matches(host, domain) or _phrase_in_anchor_text(
            _normalize_anchor_text(domain),
            text,
        ):
            return True
    for handle in anchors.handles:
        if handle in text or handle in host:
            return True
    for phrase in anchors.phrases:
        if _phrase_in_anchor_text(phrase, text):
            return True
    return False


def _url_matches_goal_anchors(url: str, goal: str) -> bool:
    anchors = _extract_goal_anchors(goal)
    if not anchors.has_any:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = _normalize_anchor_host(parsed.hostname or "")
    path = urllib.parse.unquote(parsed.path or "").casefold()
    normalized_path = _normalize_anchor_text(path)
    url_folded = url.casefold()
    host_labels = {
        label for label in re.split(r"[.-]+", host) if label
    }
    for handle in anchors.handles:
        if handle in url_folded:
            return True
    for domain in anchors.domains:
        if _host_matches(host, domain):
            return True
    for phrase in anchors.phrases:
        slug = phrase.replace(" ", "-")
        if (
            (slug and slug in path)
            or _phrase_in_anchor_text(phrase, normalized_path)
        ):
            return True
        for token in phrase.split():
            candidates = {token}
            if token.endswith("s") and len(token) > 4:
                candidates.add(token[:-1])
            if any(
                len(candidate) >= 4 and candidate in host_labels
                for candidate in candidates
            ):
                return True
    return False


def _query_supports_partial_anchor_match(
    anchors: _GoalAnchors,
    *,
    query: str,
    title: str,
    snippet: str,
) -> bool:
    """Allow a query-backed title variant with at least two shared terms."""

    if anchors.handles or anchors.domains or not anchors.phrases:
        return False
    compact_query = _normalize_anchor_text(query).replace(" ", "")
    if not compact_query:
        return False
    anchor_in_query = any(
        len(phrase.replace(" ", "")) >= 2
        and phrase.replace(" ", "") in compact_query
        for phrase in anchors.phrases
    )
    query_tokens = _search_semantic_tokens(query)
    result_tokens = _search_semantic_tokens(f"{title} {snippet}")
    shared = {
        token
        for token in query_tokens & result_tokens
        if token not in _SEMANTIC_QUERY_FILLER
        and not token.isdigit()
    }
    return len(shared) >= (2 if anchor_in_query else 3)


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
        if re.search(pattern, text):
            return True
        explicit_target_month = re.findall(
            rf"(?<!\d)((?:19|20)\d{{2}})\s*(?:年|[-/.])"
            rf"\s*0?{month}(?!\d)",
            text,
        )
        if explicit_target_month:
            return year in {int(value) for value in explicit_target_month}
        return bool(
            re.search(rf"(?<!\d)0?{month}\s*月(?!\d)", text)
        )
    else:
        year = parts[0]
        pattern = rf"(?<!\d){year}(?!\d)"
    return bool(re.search(pattern, text))


_URL_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # /YYYY/MM/DD/ or /YYYY/MM/  (separate path segments)
    re.compile(
        r"/(?P<year>(?:19|20)\d{2})"
        r"/(?P<month>0?[1-9]|1[0-2])"
        r"(?:/(?P<day>0?[1-9]|[12]\d|3[01]))?"
        r"(?=/|\.|$)"
    ),
    # /YYYY/MMDD/  (month and day concatenated into one segment)
    re.compile(
        r"/(?P<year>(?:19|20)\d{2})"
        r"/(?P<month>0?[1-9]|1[0-2])(?P<day>0?[1-9]|[12]\d|3[01])"
        r"(?=/|\.|$)"
    ),
    # /YYYY-MM-DD/ or /YYYY-MM/  (dash-separated)
    re.compile(
        r"/(?P<year>(?:19|20)\d{2})"
        r"-(?P<month>0?[1-9]|1[0-2])"
        r"(?:-(?P<day>0?[1-9]|[12]\d|3[01]))?"
        r"(?=/|\.|$)"
    ),
)


def _url_date_parts(url: str) -> tuple[int, int, int | None] | None:
    """Extract ``(year, month, day|None)`` from a date segment in a URL path.

    Recognizes ``/2026/0423/``, ``/2024/08/29/``, ``/2024-08-29/`` and
    ``/2024/08/`` style segments. Returns ``None`` when no valid date is
    present, so undated URLs (e.g. list pages) are never filtered.
    """

    try:
        path = urllib.parse.urlsplit(str(url or "").strip()).path
    except ValueError:
        return None
    if not path:
        return None
    for pattern in _URL_DATE_PATTERNS:
        match = pattern.search(path)
        if not match:
            continue
        year = int(match.group("year"))
        month = int(match.group("month"))
        day_value = match.group("day")
        day = int(day_value) if day_value else None
        if 1 <= month <= 12 and (day is None or 1 <= day <= 31):
            return year, month, day
    return None


def _url_out_of_target_period(url: str, target_date: str) -> bool:
    """True when a URL carries an explicit year that disagrees with the goal.

    Deliberately conservative: only a clear year mismatch counts as
    out-of-period, so same-year pagination links and undated URLs are
    unaffected.
    """

    if not target_date:
        return False
    try:
        target_year = int(str(target_date).split("-", 1)[0])
    except (TypeError, ValueError):
        return False
    parts = _url_date_parts(url)
    if parts is None:
        return False
    return parts[0] != target_year


_PUBLISHED_DATE_PART = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*[-/年.]\s*(\d{1,2})(?!\d)"
)


def _item_out_of_target_period(
    item: Mapping[str, Any],
    target_date: str,
) -> bool:
    """Return True when a result's explicit published month is off-target."""

    if not target_date:
        return False
    parts = [part for part in str(target_date).split("-") if part]
    if not parts:
        return False
    try:
        target_year = int(parts[0])
        target_month = int(parts[1]) if len(parts) > 1 else None
    except ValueError:
        return False
    raw_date = (
        item.get("published")
        or item.get("date")
        or item.get("pub_date")
        or item.get("publish_date")
        or ""
    )
    match = _PUBLISHED_DATE_PART.search(str(raw_date))
    if not match:
        return False
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return False
    if year != target_year:
        return True
    if target_month is not None and month != target_month:
        return True
    return False


_CN_NUMERAL_MONTHS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
}
_RANKING_DECLARED_MONTH = re.compile(
    r"(?:(?P<year>(?:19|20)\d{2})\s*年\s*)?"
    r"(?P<month>1[0-2]|0?[1-9]|[一二三四五六七八九十]{1,3})\s*月"
    r"(?:份)?\s*(?:的)?\s*"
    r"(?:微博|抖音|小红书|微信公众号|公众号|b站|哔哩哔哩)?\s*"
    r"(?:(?:粉丝|铁粉|互动|官方|月度)\s*){0,3}"
    r"(?:互动榜(?:单)?|粉丝榜(?:单)?|排行榜|榜单|排行)",
    re.IGNORECASE,
)


def _parse_declared_month(value: str) -> int | None:
    text = str(value or "").strip()
    if text in _CN_NUMERAL_MONTHS:
        return _CN_NUMERAL_MONTHS[text]
    if text.isdigit():
        month = int(text)
        if 1 <= month <= 12:
            return month
    return None


def _extract_declared_ranking_period(
    title: str,
    content: str,
) -> tuple[int | None, int] | None:
    for text in (str(title or ""), str(content or "")[:4000]):
        if not text:
            continue
        for match in _RANKING_DECLARED_MONTH.finditer(text):
            month = _parse_declared_month(match.group("month"))
            if month is None:
                continue
            year_value = match.group("year")
            year = int(year_value) if year_value else None
            return year, month
    return None


def _ranking_declared_period_matches(
    target_date: str,
    *,
    title: str,
    content: str,
) -> bool | None:
    if not target_date:
        return None
    declared = _extract_declared_ranking_period(title, content)
    if declared is None:
        return None
    try:
        parts = [int(part) for part in target_date.split("-")]
    except ValueError:
        return None
    if not parts:
        return None
    declared_year, declared_month = declared
    if len(parts) >= 2:
        target_year, target_month = parts[0], parts[1]
        if declared_month != target_month:
            return False
        if declared_year is not None and declared_year != target_year:
            return False
        return True
    target_year = parts[0]
    if declared_year is None:
        return None
    return declared_year == target_year


def _key_source_reason(
    item: Mapping[str, Any],
    url: str,
    query: str,
    goal: str = "",
    target_date: str = "",
) -> str:
    if _url_out_of_target_period(url, target_date):
        return ""
    if _item_out_of_target_period(item, target_date):
        return ""
    if is_social_post_url(url):
        return ""
    parsed = urllib.parse.urlsplit(url)
    hostname = (parsed.hostname or "").casefold()
    title = str(item.get("title") or "")
    snippet = str(item.get("snippet") or "")
    anchors = _extract_goal_anchors(goal)
    if not _goal_anchors_match_result(
        anchors,
        title=title,
        snippet=snippet,
        hostname=hostname,
    ):
        return ""

    tier = str(item.get("authority_tier") or "").strip().casefold()
    if tier in {"official", "trusted"}:
        return tier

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
    text = " ".join((title, snippet))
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
    hard_deadline_monotonic: float | None = None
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
    user_urls: set[str] = field(default_factory=set, repr=False)
    page_links: dict[str, dict[str, str]] = field(
        default_factory=dict,
        repr=False,
    )
    fetch_tasks: list[ResearchFetchTask] = field(
        default_factory=list,
        repr=False,
    )
    fetch_cache_hits: int = 0
    key_source_urls: dict[str, str] = field(default_factory=dict)
    image_candidate_urls: dict[str, str] = field(default_factory=dict)
    visual_evidence_urls: list[str] = field(default_factory=list)
    user_image_urls: set[str] = field(default_factory=set, repr=False)
    _decorative_image_urls: set[str] = field(
        default_factory=set,
        repr=False,
    )
    ranking_list_goal: bool = False
    social_post_urls: list[str] = field(default_factory=list)
    social_posts_missing_list_body: set[str] = field(
        default_factory=set,
        repr=False,
    )
    ranking_post_period_mismatches: set[str] = field(
        default_factory=set,
        repr=False,
    )
    ranking_post_image_candidates: dict[str, str] = field(
        default_factory=dict,
        repr=False,
    )
    image_candidate_origins: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        repr=False,
    )
    url_evidence_sources: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        repr=False,
    )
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
    _url_relevance: dict[str, bool] = field(
        default_factory=dict,
        repr=False,
    )
    _url_authority_tiers: dict[str, str] = field(
        default_factory=dict,
        repr=False,
    )
    _fetch_cache: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        repr=False,
    )
    _domain_rate_limiter: DomainRateLimiter = field(
        init=False,
        repr=False,
    )
    _host_health_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )
    _host_failures: dict[str, int] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _host_open_until: dict[str, float] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _finished: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if not self.target_date and self.goal:
            self.target_date = extract_target_date(self.goal)
        self.ranking_list_goal = bool(
            _RANKING_LIST_GOAL.search(self.goal or "")
        )
        self._domain_rate_limiter = DomainRateLimiter(
            self.limits.fetch_domain_interval_seconds
        )

    @property
    def deadline_monotonic(self) -> float:
        soft_deadline = self.started_at + self.limits.max_turn_seconds
        if self.hard_deadline_monotonic is None:
            return soft_deadline
        hard_cutoff = (
            self.hard_deadline_monotonic
            - max(0.0, float(self.limits.final_reserve_seconds))
        )
        return min(soft_deadline, hard_cutoff)

    def hard_remaining_seconds(self) -> float | None:
        if self.hard_deadline_monotonic is None:
            return None
        return max(0.0, self.hard_deadline_monotonic - time.monotonic())

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def elapsed_ms(self) -> int:
        return int(self.elapsed_seconds() * 1000)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def time_exceeded(self) -> bool:
        return time.monotonic() >= self.deadline_monotonic

    def host_circuit_reason(self, url: str) -> str:
        """Return a concise block reason when a host is temporarily open."""

        hostname = self._hostname(
            normalize_research_url(url) or str(url or "")
        )
        if not hostname:
            return ""
        now = time.monotonic()
        with self._host_health_lock:
            opened_until = self._host_open_until.get(hostname)
            if opened_until is not None:
                if opened_until > now:
                    return (
                        f"主机 {hostname} 连续抓取失败，本轮已触发抓取熔断；"
                        "请改用其他来源、搜索摘要或已有结果"
                    )
                self._host_open_until.pop(hostname, None)
        return ""

    def observe_host_fetch_result(
        self,
        url: str,
        *,
        ok: bool,
        failure_kind: str = "",
    ) -> None:
        """Update per-host consecutive transient failure state."""

        hostname = self._hostname(
            normalize_research_url(url) or str(url or "")
        )
        if not hostname:
            return
        transient_kinds = {"timeout", "connection", "http_5xx"}
        with self._host_health_lock:
            if ok:
                self._host_failures.pop(hostname, None)
                self._host_open_until.pop(hostname, None)
                return
            if failure_kind not in transient_kinds:
                return
            count = self._host_failures.get(hostname, 0) + 1
            self._host_failures[hostname] = count
            if count >= max(1, int(self.limits.host_failure_threshold)):
                cooldown = max(
                    0.0,
                    float(self.limits.host_circuit_cooldown_seconds),
                )
                self._host_open_until[hostname] = time.monotonic() + cooldown

    def search_limit_reason(self) -> str:
        if self.search_calls >= self.limits.max_web_searches:
            return "max_searches"
        return ""

    def fetch_limit_reason(self) -> str:
        if self.fetch_calls >= self.limits.max_web_fetches:
            return "max_fetches"
        return ""

    def is_duplicate_query(self, query: str) -> bool:
        if normalize_query(query) in self._search_keys:
            return True
        return any(
            _queries_semantically_duplicate(query, previous)
            for previous in self.search_queries
        )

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

    @staticmethod
    def _hostname(url: str) -> str:
        try:
            return (urllib.parse.urlsplit(url).hostname or "").casefold()
        except ValueError:
            return ""

    def observe_user_urls(self, urls: Iterable[str]) -> tuple[str, ...]:
        """Record URLs explicitly supplied by the user as fetch provenance."""

        observed: list[str] = []
        for raw_url in urls:
            normalized = normalize_research_url(str(raw_url or ""))
            if not normalized:
                continue
            self.user_urls.add(normalized)
            self._url_relevance[normalized] = True
            self.known_url_sources.setdefault(normalized, set()).add("user")
            if normalized not in observed:
                observed.append(normalized)
        return tuple(observed)

    def observe_page_links(
        self,
        links: Iterable[Mapping[str, Any]],
        *,
        source_url: str,
        source_relevant: bool = True,
    ) -> tuple[dict[str, str], ...]:
        """Register real links discovered in an already read public page."""

        normalized_source = normalize_research_url(source_url)
        if not normalized_source:
            return ()
        source_host = self._hostname(normalized_source)
        anchors = _extract_goal_anchors(self.goal)
        observed: list[dict[str, str]] = []
        for raw_link in links:
            if not isinstance(raw_link, Mapping):
                continue
            raw_url = str(raw_link.get("url") or raw_link.get("href") or "")
            if raw_url:
                raw_url = urllib.parse.urljoin(
                    normalized_source,
                    raw_url,
                )
            normalized = normalize_research_url(raw_url)
            if not normalized:
                continue
            text = " ".join(str(raw_link.get("text") or "").split())
            nav_kind = (
                detect_navigation(raw_url)
                or detect_navigation(text)
            )
            hostname = self._hostname(normalized)
            goal_matches = (
                not anchors.has_any
                or _url_matches_goal_anchors(normalized, self.goal)
                or _goal_anchors_match_result(
                    anchors,
                    title=text,
                    snippet="",
                    hostname=hostname,
                )
            )
            same_site = bool(
                source_host
                and hostname
                and _host_matches(hostname, source_host)
            )
            relevant = bool(
                source_relevant
                and (goal_matches or same_site or bool(nav_kind))
            )
            previous_relevant = self._url_relevance.get(normalized, False)
            self._url_relevance[normalized] = previous_relevant or relevant
            self.known_url_sources.setdefault(normalized, set()).add(
                f"page_link:{nav_kind or 'reference'}"
            )
            detail = {
                "url": normalized,
                "text": text[:300],
                "rel": str(raw_link.get("rel") or "")[:100],
                "navigation_kind": nav_kind,
                "source_url": normalized_source,
            }
            self.page_links[normalized] = detail
            if all(item["url"] != normalized for item in observed):
                observed.append(detail)
        return tuple(observed)

    def url_is_goal_relevant(self, url: str) -> bool:
        normalized = normalize_research_url(url) or str(url or "").strip()
        return bool(self._url_relevance.get(normalized, True))

    def evidence_source_for_url(self, url: str) -> dict[str, Any]:
        normalized = normalize_research_url(url) or str(url or "").strip()
        configured = self.url_evidence_sources.get(normalized)
        if isinstance(configured, Mapping):
            return dict(configured)
        evidence = classify_evidence_source(
            normalized or str(url or ""),
            transport="static",
            access_mode="anonymous",
        )
        authority = self._url_authority_tiers.get(normalized, "")
        if authority == "official" and int(evidence["tier"]) > 1:
            evidence.update(
                {
                    "class": "official_origin",
                    "tier": SOURCE_TIERS["official_origin"],
                    "label": SOURCE_LABELS["official_origin"],
                }
            )
        elif authority == "trusted" and int(evidence["tier"]) > 3:
            evidence.update(
                {
                    "class": "authoritative_repost",
                    "tier": SOURCE_TIERS["authoritative_repost"],
                    "label": SOURCE_LABELS["authoritative_repost"],
                }
            )
        return evidence

    def observe_url_evidence_source(
        self,
        url: str,
        evidence_source: Mapping[str, Any],
    ) -> None:
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized and isinstance(evidence_source, Mapping):
            self.url_evidence_sources[normalized] = dict(evidence_source)

    def fetch_candidate_reason(
        self,
        url: str,
        *,
        allow_undiscovered_single: bool = False,
    ) -> tuple[str, str]:
        """Return (block reason, provenance) for a deterministic fetch task."""

        normalized = normalize_research_url(url)
        if not normalized:
            return "网页 URL 必须是合法的 http/https 地址", "invalid_url"
        sources = self.known_url_sources.get(normalized, set())
        if not sources:
            if allow_undiscovered_single:
                return "", "explicit_tool"
            return (
                "该 URL 未由用户消息、搜索或已读正文发现，不进入研究队列",
                "undiscovered_url",
            )
        if normalized in self.user_urls or "user" in sources:
            return "", "user"
        if normalized in self.key_source_urls:
            return "", "key_source"
        if self._url_relevance.get(normalized, True):
            ordered = sorted(sources)
            return "", ordered[0] if ordered else "discovered"
        return (
            "该 URL 与本轮 goal 不相关，不进入受控研究队列",
            "goal_mismatch",
        )

    def create_fetch_task(
        self,
        url: str,
        *,
        provenance: str,
        execution_mode: str = "single",
        batch_size: int = 1,
        cache_hit: bool = False,
    ) -> ResearchFetchTask:
        normalized = normalize_research_url(url) or str(url or "").strip()
        evidence = self.evidence_source_for_url(normalized)
        task = ResearchFetchTask(
            task_id=f"fetch-task-{len(self.fetch_tasks) + 1}",
            url=str(url or "").strip(),
            normalized_url=normalized,
            provenance=provenance or "discovered",
            relevant=self.url_is_goal_relevant(normalized),
            execution_mode=execution_mode,
            batch_size=max(1, int(batch_size)),
            cache_hit=cache_hit,
            source_class=str(evidence.get("class") or "third_party"),
            source_tier=int(evidence.get("tier") or 4),
            source_label=str(
                evidence.get("label") or SOURCE_LABELS["third_party"]
            ),
            transport=str(evidence.get("transport") or "static"),
            access_mode=str(evidence.get("access_mode") or "anonymous"),
            auth_profile=str(evidence.get("auth_profile") or ""),
        )
        self.fetch_tasks.append(task)
        return task

    def cache_fetch_outcome(
        self,
        url: str,
        *,
        outcome: str,
        final_url: str = "",
        renderer: str = "",
        content_chars: int = 0,
        error: str = "",
        evidence_source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Cache only a structural summary, never the page body."""

        normalized = normalize_research_url(url) or str(url or "").strip()
        summary = {
            "outcome": outcome,
            "final_url": final_url,
            "renderer": renderer,
            "content_chars": max(0, int(content_chars)),
            "error": error[:300],
        }
        if isinstance(evidence_source, Mapping):
            summary["evidence_source"] = dict(evidence_source)
        if normalized:
            self._fetch_cache[normalized] = summary
        return dict(summary)

    def cached_fetch_summary(self, url: str) -> dict[str, Any]:
        normalized = normalize_research_url(url) or str(url or "").strip()
        summary = self._fetch_cache.get(normalized)
        return dict(summary) if summary else {}

    def record_cache_hit(self, url: str) -> dict[str, Any]:
        self.fetch_cache_hits += 1
        summary = self.cached_fetch_summary(url)
        summary["cache_hit"] = True
        return summary

    def wait_for_fetch_slot(
        self,
        url: str,
        *,
        deadline_monotonic: float | None = None,
    ) -> float:
        hostname = self._hostname(
            normalize_research_url(url) or str(url or "")
        )
        return self._domain_rate_limiter.wait(
            hostname,
            deadline_monotonic=(
                self.deadline_monotonic
                if deadline_monotonic is None
                else deadline_monotonic
            ),
        )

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

    def image_already_inspected(self, url: str) -> bool:
        normalized = normalize_research_url(url) or str(url or "").strip()
        return bool(normalized and normalized in self._inspected_image_urls)

    def observe_image_candidate(
        self,
        url: str,
        source: str,
        *,
        title: str = "",
        decorative: bool = False,
        origin: Mapping[str, Any] | None = None,
    ) -> None:
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized and normalized not in self.image_candidate_urls:
            self.image_candidate_urls[normalized] = source
        if normalized and isinstance(origin, Mapping):
            self.image_candidate_origins[normalized] = dict(origin)
        if not normalized:
            return
        if source == "user":
            self.user_image_urls.add(normalized)
            self._decorative_image_urls.discard(normalized)
            return
        if source == "fetch_asset":
            if decorative or _is_decorative_image(normalized, title):
                if normalized not in self.user_image_urls:
                    self._decorative_image_urls.add(normalized)
            elif normalized in self._decorative_image_urls:
                self._decorative_image_urls.discard(normalized)

    def observe_social_post_url(self, url: str) -> str:
        """Track a ranking-relevant social post URL for image guidance."""

        if not self.ranking_list_goal:
            return ""
        normalized = normalize_research_url(url) or str(url or "").strip()
        if not normalized or not is_social_post_url(normalized):
            return ""
        if normalized not in self.social_post_urls:
            self.social_post_urls.append(normalized)
        return normalized

    def observe_social_post_fetch(
        self,
        *,
        requested_url: str,
        final_url: str = "",
        content: str = "",
        ok: bool = False,
    ) -> str:
        """Record whether a fetched social post body lacks list text."""

        post_url = ""
        for raw_url in (requested_url, final_url):
            observed = self.observe_social_post_url(raw_url)
            if observed and not post_url:
                post_url = observed
        if not post_url or not ok:
            return post_url
        body = str(content or "").strip()
        if body and not _body_contains_ranking_list(body):
            self.social_posts_missing_list_body.add(post_url)
        return post_url

    def observe_ranking_post_period(
        self,
        post_url: str,
        *,
        period_match: bool | None,
    ) -> str:
        if not self.ranking_list_goal or period_match is None:
            return ""
        normalized = self.observe_social_post_url(post_url)
        if not normalized:
            return ""
        if period_match:
            self.ranking_post_period_mismatches.discard(normalized)
        else:
            self.ranking_post_period_mismatches.add(normalized)
        return normalized

    def observe_ranking_post_period_from_content(
        self,
        post_url: str,
        *,
        title: str,
        content: str,
        readable: bool,
        fallback: bool | None = None,
    ) -> bool | None:
        if not self.ranking_list_goal:
            return fallback
        declared = (
            _ranking_declared_period_matches(
                self.target_date,
                title=title,
                content=content,
            )
            if readable
            else None
        )
        period_match = declared if declared is not None else fallback
        self.last_target_date_present = period_match
        self.observe_ranking_post_period(
            post_url,
            period_match=period_match,
        )
        return period_match

    def observe_ranking_post_image(
        self,
        image_url: str,
        post_url: str,
        *,
        decorative: bool = False,
        period_match: bool = True,
        source_evidence: Mapping[str, Any] | None = None,
    ) -> None:
        if not self.ranking_list_goal:
            return
        normalized_image = (
            normalize_research_url(image_url) or str(image_url or "").strip()
        )
        if (
            normalized_image in self._decorative_image_urls
            or decorative
        ) and normalized_image not in self.user_image_urls:
            return
        normalized_post = self.observe_social_post_url(post_url)
        if normalized_image and normalized_post and period_match:
            self.ranking_post_image_candidates[normalized_image] = (
                normalized_post
            )
            origin = dict(
                self.image_candidate_origins.get(normalized_image, {})
            )
            origin["source_url"] = normalized_post
            origin["period_match"] = True
            if isinstance(source_evidence, Mapping):
                origin["evidence_source"] = dict(source_evidence)
            self.image_candidate_origins[normalized_image] = origin
        elif normalized_image:
            self.ranking_post_image_candidates.pop(normalized_image, None)

    def ranking_post_image_ready(self, image_url: str) -> bool:
        if not self.ranking_list_goal:
            return False
        normalized = (
            normalize_research_url(image_url) or str(image_url or "").strip()
        )
        post_url = self.ranking_post_image_candidates.get(normalized, "")
        return bool(
            post_url and post_url in self.social_posts_missing_list_body
        )

    def image_is_decorative(self, image_url: str) -> bool:
        normalized = (
            normalize_research_url(image_url) or str(image_url or "").strip()
        )
        return bool(
            normalized in self._decorative_image_urls
            and normalized not in self.user_image_urls
        )

    def image_period_mismatch(self, image_url: str) -> bool:
        normalized = (
            normalize_research_url(image_url) or str(image_url or "").strip()
        )
        origin = self.image_candidate_origins.get(normalized)
        return bool(
            self.ranking_list_goal
            and isinstance(origin, Mapping)
            and origin.get("period_match") is False
        )

    def image_candidate_origin(self, image_url: str) -> dict[str, Any]:
        normalized = (
            normalize_research_url(image_url) or str(image_url or "").strip()
        )
        origin = self.image_candidate_origins.get(normalized)
        return dict(origin) if isinstance(origin, Mapping) else {}

    def pending_ranking_image_urls(self) -> list[str]:
        if (
            not self.ranking_list_goal
            or self.image_inspection_calls
            >= max(1, self.limits.max_image_inspections)
        ):
            return []
        return [
            image_url
            for image_url, post_url in (
                self.ranking_post_image_candidates.items()
            )
            if image_url not in self._inspected_image_urls
            and post_url in self.social_posts_missing_list_body
        ]

    def ranking_image_reservation_reason(self) -> str:
        pending = self.pending_ranking_image_urls()
        if not pending:
            return ""
        urls_json = json.dumps(pending, ensure_ascii=False)
        return (
            "已找到目标月份榜单帖且正文缺少名单；请调用一次 inspect_image，"
            f"用 urls 数组传入该帖全部候选图 {urls_json}，"
            "从多张图中找出前五名名单/第一名昵称，不要继续搜索"
        )

    def register_image_inspection_attempt(self, url: str) -> None:
        self.image_inspection_calls += 1
        normalized = normalize_research_url(url) or str(url or "").strip()
        if normalized:
            self._inspected_image_urls.add(normalized)

    def register_image_inspection_attempt_many(self, urls: list[str]) -> None:
        self.image_inspection_calls += 1
        for value in urls:
            normalized = (
                normalize_research_url(value) or str(value or "").strip()
            )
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
        """Return unread key sources that still have retry capacity.

        Out-of-period URLs are skipped defensively so a clearly wrong
        year (e.g. a current page while counting a past interval) cannot
        consume the reserved fetch budget.
        """

        max_attempts = max(1, self.limits.max_key_source_fetch_attempts)
        return [
            url
            for url in self.key_source_urls
            if url not in self._fetch_succeeded
            and self._fetch_attempts.get(url, 0) < max_attempts
            and not _url_out_of_target_period(url, self.target_date)
        ]

    def exhausted_key_source_urls(self) -> list[str]:
        """Return key sources that failed all configured fetch attempts."""

        max_attempts = max(1, self.limits.max_key_source_fetch_attempts)
        return [
            url
            for url in self.key_source_urls
            if url not in self._fetch_succeeded
            and self._fetch_attempts.get(url, 0) >= max_attempts
            and not _url_out_of_target_period(url, self.target_date)
        ]

    def fetch_reservation_reason(self, url: str) -> str:
        """Protect enough fetch slots to finish an unread key source."""

        if detect_navigation(url):
            return ""
        pending = self.pending_key_source_urls()
        if not pending:
            return ""
        normalized = normalize_research_url(url) or url.strip()
        if normalized in pending:
            return ""
        if (
            self.exhausted_key_source_urls()
            and _url_matches_goal_anchors(normalized, self.goal)
        ):
            return ""
        remaining_slots = max(
            0,
            self.limits.max_web_fetches - self.fetch_calls,
        )
        if remaining_slots <= 0:
            return ""
        # 只保留最后 1 次额度给关键来源，其余放行，避免误拦正确候选页
        if remaining_slots <= 1:
            return (
                f"仅剩 {remaining_slots} 次抓取额度，需优先为关键来源"
                f" {pending[0]} 保留 1 次尝试"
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
        anchors = _extract_goal_anchors(self.goal)
        for item in results:
            if not isinstance(item, Mapping):
                continue
            url = normalize_research_url(str(item.get("url") or ""))
            if not url:
                continue
            title = str(item.get("title") or "")
            snippet = str(item.get("snippet") or "")
            hostname = self._hostname(url)
            relevant = bool(
                not anchors.has_any
                or _goal_anchors_match_result(
                    anchors,
                    title=title,
                    snippet=snippet,
                    hostname=hostname,
                )
                or _url_matches_goal_anchors(url, self.goal)
                or _query_supports_partial_anchor_match(
                    anchors,
                    query=query,
                    title=title,
                    snippet=snippet,
                )
            )
            self._url_relevance[url] = (
                self._url_relevance.get(url, False) or relevant
            )
            authority_tier = str(
                item.get("authority_tier") or ""
            ).strip().casefold()
            if authority_tier:
                self._url_authority_tiers[url] = authority_tier
            if url not in self.url_evidence_sources:
                self.url_evidence_sources[url] = (
                    search_snippet_evidence()
                )
            key_reason = _key_source_reason(
                item,
                url,
                query,
                goal=self.goal,
                target_date=self.target_date,
            )
            if key_reason and url not in self.key_source_urls:
                self.key_source_urls[url] = key_reason
            self.observe_social_post_url(url)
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
            if not sources:
                sources = {"search"}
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
        title: str = "",
    ) -> bool | None:
        if not self.target_date or not readable:
            return None
        text = f"{title}\n{content}" if title else content
        present = _text_contains_target_date(text, self.target_date)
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
        if (
            self.search_calls
            and self.fetch_calls == 0
            and self.known_url_sources
        ):
            guidance_parts.append(
                "已有候选来源但尚未读取正文：请先对最相关的原帖、官方页或"
                "第三方资料页调用 web_fetch，再决定是否继续搜索；不要连续"
                "多次只搜索不抓取。"
            )
        if self.search_limit_reason():
            guidance_parts.append(
                "搜索次数已达上限，不能再新增 web_search；请对已有候选 URL "
                "调用 web_fetch 读取正文或图片，或基于已有结果回答。"
            )
        if self.last_navigation_kind:
            guidance_parts.append(
                "本次属于分页/历史/日期导航，不增加无新增证据计数。"
            )
        if self.ranking_list_goal and self.social_post_urls:
            guidance_parts.append(
                "该榜单问题已有微博/小红书/公众号类帖子 URL：该帖名单很可能"
                "是图片，先 web_fetch 取图片候选，再 inspect_image。"
            )
        pending_ranking_images = self.pending_ranking_image_urls()
        if pending_ranking_images:
            urls_json = json.dumps(pending_ranking_images, ensure_ascii=False)
            guidance_parts.append(
                "已读取目标月份榜单帖且正文未含名单文字；请调用一次 "
                f"inspect_image，用 urls 数组传入该帖全部候选图 {urls_json}，"
                "从多张图中找出前五名名单/第一名昵称。"
            )
        elif (
            self.ranking_list_goal
            and self.ranking_post_period_mismatches
        ):
            guidance_parts.append(
                "当前读取的榜单帖月份与目标月份不匹配；不要用其配图"
                "回答，应继续寻找目标月份的帖子。"
            )
        if soft_reached:
            guidance_parts.append(
                "已达到轻量阶段预算，但系统不会因此阻止调用。请自行评估："
                "已有证据是否足以回答；还缺什么关键证据；下一次调用预期"
                "带来什么新信息。只有在存在明确未验证的高价值来源，或"
                "需要调整查询时才继续。"
            )
        if self.limits.max_web_searches_per_round is not None:
            guidance_parts.append(
                f"当前每轮最多新增 "
                f"{self.limits.max_web_searches_per_round} 个 web_search；"
                "同轮后续搜索会直接复用已有结果并跳过，不消耗搜索额度。"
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
            "ranking_list_goal": self.ranking_list_goal,
            "social_post_count": len(self.social_post_urls),
            "ranking_post_image_candidate_count": len(
                self.ranking_post_image_candidates
            ),
            "pending_ranking_image_count": len(pending_ranking_images),
            "ranking_period_mismatch_count": len(
                self.ranking_post_period_mismatches
            ),
            "authenticated_fetch_count": sum(
                1
                for task in self.fetch_tasks
                if task.access_mode == "authenticated"
            ),
            "third_party_fetch_count": sum(
                1
                for task in self.fetch_tasks
                if task.source_class == "third_party"
            ),
            "fetch_cache_size": len(self._fetch_cache),
            "fetch_cache_hits": self.fetch_cache_hits,
            "fetch_task_count": len(self.fetch_tasks),
            "fetch_parallel_limit": max(
                1,
                int(self.limits.max_parallel_fetches),
            ),
            "fetch_domain_interval_ms": int(
                self.limits.fetch_domain_interval_seconds * 1000
            ),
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
                "fetch_cache_hits": self.fetch_cache_hits,
                "fetch_task_count": len(self.fetch_tasks),
                "no_new_evidence_streak": self.no_new_evidence_streak,
                "elapsed_ms": self.elapsed_ms(),
            }
        )
        self._finished = True
        return step

    def trace(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(step) for step in self.steps)
