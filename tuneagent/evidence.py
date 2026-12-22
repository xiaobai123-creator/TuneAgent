"""Deterministic evidence-source tiers and audit metadata."""

from __future__ import annotations

import functools
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEARCH_RANKING_CONFIG_PATH = PROJECT_ROOT / "config" / "search_ranking.toml"
EVIDENCE_SOURCE_CONFIG_PATH = PROJECT_ROOT / "config" / "evidence_sources.toml"

SOURCE_TIERS = {
    "official_origin": 1,
    "official_api": 2,
    "authoritative_repost": 3,
    "third_party": 4,
    "public_mirror": 5,
    "search_snippet": 6,
}
SOURCE_LABELS = {
    "official_origin": "官方主页/原帖",
    "official_api": "官方公开 API/RSS",
    "authoritative_repost": "权威媒体转载",
    "third_party": "第三方公开平台",
    "public_mirror": "公开镜像/备份",
    "search_snippet": "搜索摘要（仅线索）",
}
_STRUCTURED_TYPES = {
    "application/json",
    "application/xml",
    "application/rss+xml",
    "application/atom+xml",
    "text/xml",
}


@functools.lru_cache(maxsize=1)
def _source_rules() -> dict[str, Any]:
    ranking = tomllib.loads(
        SEARCH_RANKING_CONFIG_PATH.read_text(encoding="utf-8")
    )
    evidence = tomllib.loads(
        EVIDENCE_SOURCE_CONFIG_PATH.read_text(encoding="utf-8")
    )
    authority = ranking.get("authority", {})
    configured = evidence.get("evidence_sources", {})
    return {
        "official_hosts": tuple(
            str(item).casefold()
            for item in authority.get("official", ())
        ),
        "trusted_hosts": tuple(
            str(item).casefold()
            for item in authority.get("trusted", ())
        ),
        "primary_platforms": tuple(
            str(item).casefold()
            for item in configured.get("primary_platforms", ())
        ),
        "third_party": tuple(
            str(item).casefold()
            for item in configured.get("third_party", ())
        ),
        "public_mirrors": tuple(
            str(item).casefold()
            for item in configured.get("public_mirrors", ())
        ),
        "mirror_path_hints": tuple(
            str(item).casefold()
            for item in configured.get("mirror_path_hints", ())
        ),
        "mirror_title_hints": tuple(
            str(item).casefold()
            for item in configured.get("mirror_title_hints", ())
        ),
        "api_path_hints": tuple(
            str(item).casefold()
            for item in configured.get("api_path_hints", ())
        ),
    }


def _host_matches(hostname: str, suffix: str) -> bool:
    normalized = hostname.casefold().rstrip(".")
    target = suffix.casefold().rstrip(".")
    return normalized == target or normalized.endswith("." + target)


def _is_api_like(
    *,
    media_type: str,
    path: str,
    rules: Mapping[str, Any],
) -> bool:
    if media_type in _STRUCTURED_TYPES or media_type.endswith(
        ("+json", "+xml")
    ):
        return True
    folded_path = path.casefold()
    return any(
        hint in folded_path
        for hint in rules["api_path_hints"]
    )


def _source_class_for_url(
    url: str,
    *,
    title: str,
    content_type: str,
) -> tuple[str, str]:
    rules = _source_rules()
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        hostname = (parsed.hostname or "").casefold().rstrip(".")
        path = parsed.path or ""
    except ValueError:
        hostname = ""
        path = ""
    media_type = str(content_type or "").split(";", 1)[0].strip().casefold()
    folded_title = str(title or "").casefold()
    folded_path = path.casefold()

    if hostname and any(
        _host_matches(hostname, suffix)
        for suffix in rules["third_party"]
    ):
        return "third_party", "第三方数据平台"

    if (
        (
            hostname
            and any(
                _host_matches(hostname, suffix)
                for suffix in rules["public_mirrors"]
            )
        )
        or any(hint in folded_path for hint in rules["mirror_path_hints"])
        or any(hint in folded_title for hint in rules["mirror_title_hints"])
    ):
        return "public_mirror", SOURCE_LABELS["public_mirror"]

    is_official_host = bool(hostname) and (
        any(
            _host_matches(hostname, suffix)
            for suffix in rules["official_hosts"]
        )
        or any(
            _host_matches(hostname, suffix)
            for suffix in rules["primary_platforms"]
        )
    )
    is_trusted_host = bool(hostname) and any(
        _host_matches(hostname, suffix)
        for suffix in rules["trusted_hosts"]
    )
    api_like = _is_api_like(
        media_type=media_type,
        path=path,
        rules=rules,
    )
    if is_official_host:
        if api_like:
            return "official_api", SOURCE_LABELS["official_api"]
        return "official_origin", SOURCE_LABELS["official_origin"]
    if api_like and hostname.startswith("api.") and is_trusted_host:
        return "official_api", SOURCE_LABELS["official_api"]
    if is_trusted_host:
        return "authoritative_repost", SOURCE_LABELS["authoritative_repost"]
    return "third_party", "其他第三方公开来源"


def classify_evidence_source(
    url: str,
    *,
    title: str = "",
    content_type: str = "",
    transport: str = "static",
    access_mode: str = "anonymous",
    auth_profile: str = "",
) -> dict[str, Any]:
    """Return source class/weight plus orthogonal transport and access state."""

    if transport == "firecrawl":
        access_mode = "anonymous"
        auth_profile = ""
    normalized_access = (
        "authenticated" if access_mode == "authenticated" else "anonymous"
    )
    if normalized_access == "anonymous":
        auth_profile = ""
    source_class, label = _source_class_for_url(
        url,
        title=title,
        content_type=content_type,
    )
    return {
        "class": source_class,
        "tier": SOURCE_TIERS[source_class],
        "label": label,
        "transport": str(transport or "static"),
        "access_mode": normalized_access,
        "auth_profile": str(auth_profile or ""),
    }


def search_snippet_evidence() -> dict[str, Any]:
    return {
        "class": "search_snippet",
        "tier": SOURCE_TIERS["search_snippet"],
        "label": SOURCE_LABELS["search_snippet"],
        "transport": "search",
        "access_mode": "anonymous",
        "auth_profile": "",
    }


def normalize_evidence_source(
    value: Any,
    *,
    fallback_url: str,
    fallback_transport: str = "static",
    fallback_access_mode: str = "anonymous",
    fallback_auth_profile: str = "",
    title: str = "",
    content_type: str = "",
) -> dict[str, Any]:
    """Validate tool-supplied evidence metadata and fill safe defaults."""

    fallback = classify_evidence_source(
        fallback_url,
        title=title,
        content_type=content_type,
        transport=fallback_transport,
        access_mode=fallback_access_mode,
        auth_profile=fallback_auth_profile,
    )
    if not isinstance(value, Mapping):
        return fallback
    source_class = str(value.get("class") or "").strip().casefold()
    if source_class not in SOURCE_TIERS:
        return fallback
    tier = SOURCE_TIERS[source_class]
    transport = str(value.get("transport") or fallback["transport"])
    access_mode = str(
        value.get("access_mode") or fallback["access_mode"]
    )
    auth_profile = str(value.get("auth_profile") or "")
    if transport == "firecrawl":
        access_mode = "anonymous"
        auth_profile = ""
    if access_mode != "authenticated":
        access_mode = "anonymous"
        auth_profile = ""
    return {
        "class": source_class,
        "tier": tier,
        "label": str(
            value.get("label") or SOURCE_LABELS[source_class]
        ),
        "transport": transport,
        "access_mode": access_mode,
        "auth_profile": auth_profile,
    }


def evidence_sort_key(value: Mapping[str, Any]) -> tuple[int, str]:
    try:
        tier = int(value.get("tier") or 99)
    except (TypeError, ValueError):
        tier = 99
    return tier, str(value.get("label") or "")


def is_high_authority_evidence(
    url: str,
    *,
    authority_tier: str = "",
    title: str = "",
    content_type: str = "",
) -> bool:
    if authority_tier.casefold() in {"official", "trusted"}:
        return True
    source = classify_evidence_source(
        url,
        title=title,
        content_type=content_type,
    )
    return int(source["tier"]) <= SOURCE_TIERS["authoritative_repost"]
