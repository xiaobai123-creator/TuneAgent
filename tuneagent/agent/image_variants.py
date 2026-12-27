"""Generic image URL variant selection with lazy domain adapters.

Core image inspection prefers the largest candidate supplied by the page.
A small domain adapter table may describe site-wide thumbnail variants (not
specific content, accounts, or questions) so smaller thumbnails can be upgraded
while always keeping the original URL as fallback.
"""

from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

ImageVariantHandler = Callable[[str], list[str]]


def _url_with_path(url: str, path: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            path,
            parsed.query,
            parsed.fragment,
        )
    )


_SINA_SMALL_SIZE = re.compile(r"/(?:thumbnail|small|bmiddle|middle)/")


def _sinaimg_variants(url: str) -> list[str]:
    parsed = urlsplit(url)
    upgraded_path = _SINA_SMALL_SIZE.sub("/large/", parsed.path, count=1)
    if upgraded_path == parsed.path:
        return [url]
    return [_url_with_path(url, upgraded_path), url]


# Domain-wide, content-agnostic handlers selected by hostname suffix.
_DOMAIN_IMAGE_VARIANT_RULES: tuple[tuple[tuple[str, ...], ImageVariantHandler], ...] = (
    (("sinaimg.cn", "sinaimg.com"), _sinaimg_variants),
)


def image_url_variants(url: str) -> list[str]:
    """Return preferred high-resolution candidates followed by original URL."""

    text = str(url or "").strip()
    if not text:
        return []
    try:
        parsed = urlsplit(text)
        hostname = (parsed.hostname or "").casefold().rstrip(".")
    except ValueError:
        return [text]
    variants: list[str] = []
    for suffixes, handler in _DOMAIN_IMAGE_VARIANT_RULES:
        if any(
            hostname == suffix or hostname.endswith("." + suffix)
            for suffix in suffixes
        ):
            try:
                variants.extend(handler(text))
            except Exception:
                pass
            break
    if text not in variants:
        variants.append(text)
    ordered: list[str] = []
    for item in variants:
        if item and item not in ordered:
            ordered.append(item)
    return ordered
