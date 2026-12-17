"""Deterministic routing hints for questions that need public web research."""

from __future__ import annotations

import re
from dataclasses import dataclass

_HTTP_URL = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
_IMAGE_URL_PATH = re.compile(
    r"\.(?:png|jpe?g|webp|gif)(?:$|[?#])",
    re.IGNORECASE,
)
_IMAGE_INTENT_TERMS = (
    "图片",
    "图像",
    "截图",
    "图表",
    "曲线图",
    "折线图",
    "柱状图",
    "条形图",
    "饼图",
    "榜单图",
    "头像",
    "海报",
    "照片",
    "这张图",
    "这幅图",
    "看图",
    "图中的",
    "图里",
)
_IMAGE_INTENT_EN = re.compile(
    r"\b(?:gif|image|photo|screenshot|chart|graph|plot|diagram)\b",
    re.IGNORECASE,
)
_PURE_CHAT = re.compile(
    r"^(?:你好|您好|嗨|hi|hello|谢谢|多谢|感谢|好的|收到|再见|bye)"
    r"[\s!！。,.，?？~～]*$",
    re.IGNORECASE,
)

_INTENT_TERMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "freshness",
        (
            "最新",
            "近期",
            "最近",
            "今天",
            "昨天",
            "今日",
            "当前",
            "实时",
            "新闻",
            "刚刚",
            "峰会",
            "APEC",
        ),
    ),
    ("release", ("发布", "更新", "公告", "版本")),
    ("origin", ("出处", "溯源", "最早", "原视频", "梗", "热梗")),
    (
        "artifact",
        (
            "图片",
            "gif",
            "图",
            "表情包",
            "视频",
            "链接",
            "网址",
            "网页版",
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class WebIntent:
    """Visible, deterministic description of why a turn needs the web."""

    required: bool
    prefer_fetch: bool
    matched_terms: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()


def _strip_trailing_url_punctuation(value: str) -> str:
    return value.rstrip(".,;:!?，。；：！？）)]}")


def extract_user_urls(user_text: str) -> tuple[str, ...]:
    """Return HTTP(S) URLs explicitly supplied by the user."""

    if not isinstance(user_text, str):
        return ()
    values: list[str] = []
    for match in _HTTP_URL.finditer(user_text):
        url = _strip_trailing_url_punctuation(match.group(0))
        if url and url not in values:
            values.append(url)
    return tuple(values)


def looks_like_image_url(value: str) -> bool:
    """Return whether the URL path names one of the supported image types."""

    return bool(_IMAGE_URL_PATH.search(str(value or "").strip()))


def detect_image_intent(user_text: str) -> bool:
    """Return whether the user explicitly asks for image-based evidence."""

    text = " ".join(str(user_text or "").split())
    if not text:
        return False
    folded = text.casefold()
    if any(term.casefold() in folded for term in _IMAGE_INTENT_TERMS):
        return True
    if _IMAGE_INTENT_EN.search(text):
        return True
    return any(looks_like_image_url(url) for url in extract_user_urls(text))


def detect_web_intent(user_text: str) -> WebIntent:
    """Classify whether a user request should require public web research."""

    text = " ".join(str(user_text or "").split())
    if not text or _PURE_CHAT.fullmatch(text):
        return WebIntent(required=False, prefer_fetch=False)

    explicit_urls = extract_user_urls(text)
    folded = text.casefold()
    matched_terms: list[str] = []
    categories: list[str] = []
    for category, terms in _INTENT_TERMS:
        category_matches = [
            term for term in terms if term.casefold() in folded
        ]
        if not category_matches:
            continue
        categories.append(category)
        for term in category_matches:
            if term not in matched_terms:
                matched_terms.append(term)

    if explicit_urls:
        return WebIntent(
            required=True,
            prefer_fetch=True,
            matched_terms=tuple(matched_terms),
            categories=tuple(dict.fromkeys((*categories, "explicit_url"))),
        )
    return WebIntent(
        required=bool(matched_terms),
        prefer_fetch=False,
        matched_terms=tuple(matched_terms),
        categories=tuple(categories),
    )


def detect_web_required(user_text: str) -> bool:
    """Return whether a request must perform web research before answering."""

    return detect_web_intent(user_text).required
