"""Deterministic cleaning, availability filtering, and fallback sorting."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from tuneagent.cleaning.models import Song

SUPPORTED_SORT_VALUES = frozenset({"hot", "plays", "likes", "favorites"})
SUPPORTED_AVAILABILITY_VALUES = frozenset({"all", "free", "playable"})
FREE_FEE = 0
AVAILABLE_FEES = frozenset({FREE_FEE})
_NON_WORD_PATTERN = re.compile(r"[\W_]+", re.UNICODE)

SORT_LABELS = {
    "hot": (
        "原始榜单顺序",
        "平台返回默认搜索顺序，未提供独立热度指标；保留原始顺序作为热度回退",
    ),
    "plays": (
        "歌曲 ID 降序（回退）",
        "平台原始数据缺少播放量；使用歌曲 ID 降序作为确定性回退",
    ),
    "likes": (
        "歌曲 ID 降序（回退）",
        "平台原始数据缺少点赞量；使用歌曲 ID 降序作为确定性回退",
    ),
    "favorites": (
        "歌曲 ID 降序（回退）",
        "平台原始数据缺少收藏量；使用歌曲 ID 降序作为确定性回退",
    ),
}


def normalize_text(value: str) -> str:
    """Normalize case, Unicode width, whitespace, and punctuation."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return _NON_WORD_PATTERN.sub("", normalized)


def normalized_artist_key(song: Song) -> str:
    normalized_artists = sorted(
        artist
        for artist in (normalize_text(name) for name in song.artists)
        if artist
    )
    return "|".join(normalized_artists)


def is_free(song: Song) -> bool:
    """Return whether the platform fee indicates a free track."""
    return (
        isinstance(song.fee, int)
        and not isinstance(song.fee, bool)
        and song.fee == FREE_FEE
    )


def is_available(song: Song) -> bool:
    """Compatibility alias for zero-fee classification, not account access."""
    return is_free(song)


@dataclass(frozen=True, slots=True)
class CleaningReport:
    raw_count: int
    deduplicated_count: int
    free_count: int
    vip_count: int
    paid_count: int
    unknown_fee_count: int
    permission_checked_count: int
    permission_unknown_count: int
    final_count: int
    target_limit: int
    availability: str
    sort_by: str
    sort_metric_name: str
    sort_fallback_reason: str

    @property
    def duplicate_count(self) -> int:
        return self.raw_count - self.deduplicated_count

    def summary(self) -> str:
        shortfall = ""
        if self.final_count < self.target_limit:
            shortfall = f"（目标 {self.target_limit}，候选不足）"
        return (
            f"原始 {self.raw_count} 条 -> 去重后 {self.deduplicated_count} 条"
            f" -> 免费 {self.free_count} / VIP {self.vip_count}"
            f" / 付费 {self.paid_count} / 费用未知 {self.unknown_fee_count}"
            f" -> 权限未检测 {self.permission_unknown_count}"
            f" -> 最终 Top {self.final_count}{shortfall}"
        )

    def to_dict(self) -> dict[str, str | int]:
        return {
            "summary": self.summary(),
            "raw_count": self.raw_count,
            "deduplicated_count": self.deduplicated_count,
            "free_count": self.free_count,
            "vip_count": self.vip_count,
            "paid_count": self.paid_count,
            "unknown_fee_count": self.unknown_fee_count,
            "permission_checked_count": self.permission_checked_count,
            "permission_unknown_count": self.permission_unknown_count,
            "final_count": self.final_count,
            "target_limit": self.target_limit,
            "availability": self.availability,
            "duplicate_count": self.duplicate_count,
            "sort_by": self.sort_by,
            "sort_metric_name": self.sort_metric_name,
            "sort_fallback_reason": self.sort_fallback_reason,
        }


@dataclass(frozen=True, slots=True)
class CleaningResult:
    songs: tuple[Song, ...]
    report: CleaningReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "report": self.report.to_dict(),
            "songs": [song.to_dict() for song in self.songs],
        }


class CleaningPipeline:
    """Deduplicate, classify, filter by explicit policy, and sort songs."""

    def deduplicate(self, songs: Iterable[Song]) -> list[Song]:
        deduplicated: list[Song] = []
        seen_ids: set[int] = set()
        seen_identities: set[tuple[str, str]] = set()

        for song in songs:
            if song.id in seen_ids:
                continue

            identity = (normalize_text(song.title), normalized_artist_key(song))
            if identity in seen_identities:
                continue

            seen_ids.add(song.id)
            seen_identities.add(identity)
            deduplicated.append(song)
        return deduplicated

    def filter_free(self, songs: Iterable[Song]) -> list[Song]:
        return [song for song in songs if is_free(song)]

    def filter_available(self, songs: Iterable[Song]) -> list[Song]:
        """Compatibility alias for free filtering, not account access."""
        return self.filter_free(songs)

    def sort_songs(self, songs: Iterable[Song], sort_by: str) -> list[Song]:
        if sort_by not in SUPPORTED_SORT_VALUES:
            supported = ", ".join(sorted(SUPPORTED_SORT_VALUES))
            raise ValueError(
                f"unsupported sort_by {sort_by!r}; expected one of {supported}"
            )

        song_list = list(songs)
        if sort_by == "hot":
            return song_list
        return sorted(
            song_list,
            key=lambda song: (-song.id, normalize_text(song.title)),
        )

    @staticmethod
    def _fee_counts(songs: Iterable[Song]) -> tuple[int, int, int, int]:
        free_count = 0
        vip_count = 0
        paid_count = 0
        unknown_fee_count = 0
        for song in songs:
            if song.fee == 0:
                free_count += 1
            elif song.fee in {1, 8}:
                vip_count += 1
            elif song.fee == 4:
                paid_count += 1
            else:
                unknown_fee_count += 1
        return free_count, vip_count, paid_count, unknown_fee_count

    def run(
        self,
        songs: Iterable[Song],
        sort_by: str = "hot",
        limit: int = 15,
        *,
        availability: str = "all",
        permitted_song_ids: Iterable[int] | None = None,
        permission_checked_song_ids: Iterable[int] | None = None,
    ) -> CleaningResult:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("clean result limit must be an integer")
        if not 1 <= limit <= 100:
            raise ValueError("clean result limit must be between 1 and 100")
        if sort_by not in SUPPORTED_SORT_VALUES:
            supported = ", ".join(sorted(SUPPORTED_SORT_VALUES))
            raise ValueError(
                f"unsupported sort_by {sort_by!r}; expected one of {supported}"
            )
        if availability not in SUPPORTED_AVAILABILITY_VALUES:
            supported = ", ".join(sorted(SUPPORTED_AVAILABILITY_VALUES))
            raise ValueError(
                f"unsupported availability {availability!r}; "
                f"expected one of {supported}"
            )

        raw_songs = list(songs)
        deduplicated = self.deduplicate(raw_songs)
        free_count, vip_count, paid_count, unknown_fee_count = self._fee_counts(
            deduplicated
        )
        permitted = set(permitted_song_ids or ())
        checked_ids = set(permission_checked_song_ids or ())
        if availability == "all":
            candidates = deduplicated
        elif availability == "free":
            candidates = self.filter_free(deduplicated)
        else:
            candidates = [
                song for song in deduplicated if song.id in permitted
            ]

        ordered = self.sort_songs(candidates, sort_by)
        final_songs = ordered[:limit]
        metric_name, fallback_reason = SORT_LABELS[sort_by]
        if availability == "playable" and not checked_ids:
            permission_unknown_count = len(deduplicated)
        else:
            permission_unknown_count = sum(
                1 for song in final_songs if song.id not in checked_ids
            )
        permission_checked_count = sum(
            1 for song in deduplicated if song.id in checked_ids
        )
        report = CleaningReport(
            raw_count=len(raw_songs),
            deduplicated_count=len(deduplicated),
            free_count=free_count,
            vip_count=vip_count,
            paid_count=paid_count,
            unknown_fee_count=unknown_fee_count,
            permission_checked_count=permission_checked_count,
            permission_unknown_count=permission_unknown_count,
            final_count=len(final_songs),
            target_limit=limit,
            availability=availability,
            sort_by=sort_by,
            sort_metric_name=metric_name,
            sort_fallback_reason=fallback_reason,
        )
        return CleaningResult(songs=tuple(final_songs), report=report)
