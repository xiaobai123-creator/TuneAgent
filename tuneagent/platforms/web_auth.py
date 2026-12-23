"""Optional, read-only authenticated web access using environment cookies."""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import sys
import urllib.parse
from dataclasses import dataclass, field
from typing import Mapping

_AUTH_ENV_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "weibo",
        "WEIBO_COOKIE",
        ("weibo.com", "weibo.cn"),
    ),
    (
        "douyin",
        "DOUYIN_COOKIE",
        ("douyin.com", "iesdouyin.com"),
    ),
    (
        "zhihu",
        "ZHIHU_COOKIE",
        ("zhihu.com",),
    ),
    (
        "xiaohongshu",
        "XIAOHONGSHU_COOKIE",
        ("xiaohongshu.com",),
    ),
    (
        "bilibili",
        "BILIBILI_COOKIE",
        ("bilibili.com",),
    ),
    (
        "kuaishou",
        "KUAISHOU_COOKIE",
        ("kuaishou.com",),
    ),
)
_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f]")
_COOKIE_ATTRIBUTES = {
    "domain",
    "expires",
    "httponly",
    "max-age",
    "path",
    "samesite",
    "secure",
}


@dataclass(frozen=True, slots=True)
class WebAuthProfile:
    platform: str
    cookie_header: str = field(repr=False)
    cookie_pairs: tuple[tuple[str, str], ...] = field(repr=False)
    domains: tuple[str, ...]

    def matches(self, hostname: str) -> int:
        normalized = hostname.casefold().rstrip(".")
        longest = 0
        for domain in self.domains:
            suffix = domain.casefold().rstrip(".")
            if normalized == suffix or normalized.endswith("." + suffix):
                longest = max(longest, len(suffix))
        return longest

    def secret_values(self) -> tuple[str, ...]:
        values = [self.cookie_header]
        for _name, value in self.cookie_pairs:
            if len(value) >= 4:
                values.append(value)
        return tuple(dict.fromkeys(values))


@dataclass(frozen=True, slots=True)
class WebAuthConfig:
    profiles: tuple[WebAuthProfile, ...] = ()

    def profile_for_url(self, url: str) -> WebAuthProfile | None:
        try:
            parsed = urllib.parse.urlsplit(str(url or "").strip())
            hostname = (parsed.hostname or "").casefold().rstrip(".")
        except ValueError:
            return None
        # Never send authentication cookies over cleartext HTTP.
        if (
            parsed.scheme.lower() != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        matches = [
            (profile.matches(hostname), index, profile)
            for index, profile in enumerate(self.profiles)
            if profile.matches(hostname)
        ]
        if not matches:
            return None
        matches.sort(key=lambda item: (-item[0], item[1]))
        return matches[0][2]

    def secret_values(self) -> tuple[str, ...]:
        values: list[str] = []
        for profile in self.profiles:
            for value in profile.secret_values():
                if value and value not in values:
                    values.append(value)
        return tuple(values)

    def public_status(self) -> dict[str, object]:
        return {
            "enabled": bool(self.profiles),
            "profiles": [
                {
                    "platform": profile.platform,
                    "domains": list(profile.domains),
                }
                for profile in self.profiles
            ],
        }


_RUNTIME_AUTH_CONFIG: contextvars.ContextVar[WebAuthConfig | None] = (
    contextvars.ContextVar(
        "tuneagent_web_auth_config",
        default=None,
    )
)


def _parse_cookie_header(raw_value: str) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    raw = str(raw_value or "").strip()
    if raw.casefold().startswith("cookie:"):
        raw = raw[7:].strip()
    if not raw or _CONTROL_CHAR.search(raw):
        return None
    parsed: dict[str, str] = {}
    for raw_part in raw.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        # Skip non-``name=value`` segments (e.g. a trailing ``...``
        # placeholder or ``HttpOnly``/``Secure`` flags) instead of rejecting
        # the whole header, so partially valid cookies still parse.
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name.casefold() in _COOKIE_ATTRIBUTES:
            continue
        if not name or not _COOKIE_NAME.fullmatch(name):
            return None
        if not value:
            continue  # skip empty-value fields (e.g. placeholder d_c0=)
        if _CONTROL_CHAR.search(value):
            return None
        parsed[name] = value
    if not parsed:
        return None
    pairs = tuple(parsed.items())
    header = "; ".join(f"{name}={value}" for name, value in pairs)
    return header, pairs


_WARNED_INVALID_COOKIES: set[str] = set()


def _warn_invalid_cookie(platform: str, raw_value: str) -> None:
    """Emit a non-secret warning when a configured cookie fails to parse."""

    if platform in _WARNED_INVALID_COOKIES:
        return
    _WARNED_INVALID_COOKIES.add(platform)
    stripped = raw_value.strip()
    hint = ""
    if stripped.endswith("..."):
        hint = "（疑似被截断，结尾为 \"...\"）"
    elif "=" not in stripped:
        hint = "（缺少 name=value 键值对，请写成 name=<token> 形式）"
    print(
        f"[tuneagent] 警告：平台 {platform} 的登录态 Cookie 未通过解析，"
        f"将以匿名方式访问该平台{hint}。",
        file=sys.stderr,
    )


def load_web_auth_config(
    environ: Mapping[str, str] | None = None,
) -> WebAuthConfig:
    """Load only explicitly allowlisted platform cookie variables."""

    env = os.environ if environ is None else environ
    profiles: list[WebAuthProfile] = []
    for platform, env_name, domains in _AUTH_ENV_RULES:
        raw_value = str(env.get(env_name, "") or "")
        parsed = _parse_cookie_header(raw_value)
        if parsed is None:
            if raw_value.strip():
                _warn_invalid_cookie(platform, raw_value)
            continue
        cookie_header, cookie_pairs = parsed
        profiles.append(
            WebAuthProfile(
                platform=platform,
                cookie_header=cookie_header,
                cookie_pairs=cookie_pairs,
                domains=domains,
            )
        )
    return WebAuthConfig(profiles=tuple(profiles))


@contextlib.contextmanager
def web_auth_runtime_context(config: WebAuthConfig):
    """Pin environment-derived authentication for one request."""

    token = _RUNTIME_AUTH_CONFIG.set(config)
    try:
        yield
    finally:
        _RUNTIME_AUTH_CONFIG.reset(token)


def current_web_auth_config() -> WebAuthConfig:
    configured = _RUNTIME_AUTH_CONFIG.get()
    return configured if configured is not None else load_web_auth_config()


def current_web_auth_profile(url: str) -> WebAuthProfile | None:
    return current_web_auth_config().profile_for_url(url)


def current_web_auth_secret_values() -> tuple[str, ...]:
    return current_web_auth_config().secret_values()


def web_auth_audit(url: str) -> dict[str, str]:
    """Return non-secret audit state for one URL."""

    profile = current_web_auth_profile(url)
    return {
        "access_mode": "authenticated" if profile else "anonymous",
        "auth_profile": profile.platform if profile else "",
    }
