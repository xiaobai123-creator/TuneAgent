"""Per-request adaptive web research state with explicit safety limits."""

from __future__ import annotations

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


@dataclass
class WebResearchState:
    """Mutable state isolated to one user request."""

    limits: AgentLimits = field(default_factory=AgentLimits)
    started_at: float = field(default_factory=time.monotonic)
    search_calls: int = 0
    fetch_calls: int = 0
    search_queries: list[str] = field(default_factory=list)
    attempted_urls: list[str] = field(default_factory=list)
    valid_content_count: int = 0
    valid_artifact_count: int = 0
    no_new_evidence_streak: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = ""
    known_url_sources: dict[str, set[str]] = field(default_factory=dict)
    _search_keys: set[str] = field(default_factory=set, repr=False)
    _fetch_keys: set[str] = field(default_factory=set, repr=False)
    _finished: bool = field(default=False, repr=False)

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
        return bool(normalized) and normalized in self._fetch_keys

    def register_search(self, query: str) -> None:
        self.search_calls += 1
        self.search_queries.append(" ".join(query.split()))
        self._search_keys.add(normalize_query(query))

    def register_fetch(self, url: str) -> None:
        normalized = normalize_research_url(url)
        self.fetch_calls += 1
        self.attempted_urls.append(normalized or url.strip())
        if normalized:
            self._fetch_keys.add(normalized)

    def observe_search_results(
        self,
        results: Iterable[Mapping[str, Any]],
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

    def observe_fetch_result(
        self,
        content: str,
        *,
        ok: bool,
        error: str = "",
        artifact_valid: bool = False,
    ) -> tuple[bool, bool, str]:
        """Return (valid_content, new_evidence, outcome)."""

        if not ok:
            lowered = error.casefold()
            outcome = (
                "timeout"
                if "timeout" in lowered
                or "timed out" in lowered
                or "超时" in lowered
                else "error"
            )
            return False, False, outcome
        body = content.strip()
        if not body:
            if artifact_valid:
                self.valid_artifact_count += 1
                return False, True, "media"
            return False, False, "empty"
        if len(body) < self.limits.min_valid_content_chars:
            if artifact_valid:
                self.valid_artifact_count += 1
                return False, True, "media"
            return False, False, "insufficient_body"
        if artifact_valid:
            self.valid_artifact_count += 1
        self.valid_content_count += 1
        return True, True, "success"

    def update_no_new_evidence(self, new_evidence: bool) -> int:
        if new_evidence:
            self.no_new_evidence_streak = 0
        else:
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
        guidance = ""
        if self.no_new_evidence_streak:
            guidance = "上一次调用没有新增唯一来源或有效正文。"
        if soft_reached:
            guidance += (
                "已达到轻量阶段预算，但系统不会因此阻止调用。请自行评估："
                "已有证据是否足以回答；还缺什么关键证据；下一次调用预期"
                "带来什么新信息。只有在存在明确未验证的高价值来源，或"
                "需要调整查询时才继续。"
            )
        return {
            "search_calls": self.search_calls,
            "fetch_calls": self.fetch_calls,
            "valid_content_count": self.valid_content_count,
            "valid_artifact_count": self.valid_artifact_count,
            "unique_result_urls": len(self.known_url_sources),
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
                "no_new_evidence_streak": self.no_new_evidence_streak,
                "elapsed_ms": self.elapsed_ms(),
            }
        )
        self._finished = True
        return step

    def trace(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(step) for step in self.steps)
