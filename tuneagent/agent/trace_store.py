"""Bounded, sanitized trace persistence for the interactive CLI."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from tuneagent.platforms.firecrawl_fetch import redact_sensitive_text

MAX_STORED_TRACES = 10
MAX_QUESTION_CHARS = 2000
MAX_FINAL_ANSWER_CHARS = 4000
DEFAULT_TRACE_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "traces"
    / "recent_turns.jsonl"
)

_SECRET_ENV_NAMES = (
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "TAVILY_API_KEY",
    "FIRECRAWL_API_KEY",
    "TUNEAGENT_HARNESS_TEMP_KEY",
    "NETEASE_COOKIE",
    "NETEASE_MUSIC_U",
    "WEIBO_COOKIE",
    "DOUYIN_COOKIE",
    "ZHIHU_COOKIE",
    "XIAOHONGSHU_COOKIE",
    "BILIBILI_COOKIE",
    "KUAISHOU_COOKIE",
)


def _secret_values() -> tuple[str, ...]:
    values: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if len(text) >= 4 and text not in values:
            values.append(text)

    for name in _SECRET_ENV_NAMES:
        raw = os.getenv(name, "").strip()
        if not raw:
            continue
        add(raw)
        if name.endswith("_COOKIE"):
            for part in raw.split(";"):
                _, separator, cookie_value = part.partition("=")
                if separator:
                    add(cookie_value.strip())
    return tuple(values)


def _sanitize_text(
    value: Any,
    *,
    secrets: tuple[str, ...],
    limit: int | None = None,
) -> str:
    text = redact_sensitive_text(
        value,
        secrets=secrets,
        max_chars=None,
    )
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _sanitize_value(value: Any, *, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value, secrets=secrets)
    if isinstance(value, Mapping):
        return {
            _sanitize_text(key, secrets=secrets): _sanitize_value(
                item,
                secrets=secrets,
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_value(item, secrets=secrets)
            for item in value
        ]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return _sanitize_text(str(value), secrets=secrets)


def _read_existing(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(item, Mapping):
            entries.append(dict(item))
    return entries


def load_trace_turns(
    path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Load stored trace records, tolerating damaged lines."""

    target = Path(path) if path is not None else DEFAULT_TRACE_PATH
    return _read_existing(target)


def append_trace_turn(
    question: str,
    final_answer: str,
    research_trace: Iterable[Mapping[str, Any]] | None,
    *,
    path: str | os.PathLike[str] | None = None,
    max_entries: int = MAX_STORED_TRACES,
) -> Path | None:
    """Persist one sanitized turn and keep only the latest entries."""

    if isinstance(max_entries, bool) or not isinstance(max_entries, int):
        raise ValueError("max_entries must be an integer")
    if max_entries < 1:
        raise ValueError("max_entries must be positive")
    if research_trace is None:
        return None
    if isinstance(research_trace, Mapping):
        raw_steps: list[Any] = [research_trace]
    else:
        try:
            raw_steps = list(research_trace)
        except TypeError:
            return None
    steps = [
        step
        for step in raw_steps
        if isinstance(step, Mapping)
    ]
    if not steps:
        return None

    secrets = _secret_values()
    record = {
        "timestamp": dt.datetime.now().astimezone().isoformat(
            timespec="seconds"
        ),
        "question": _sanitize_text(
            question,
            secrets=secrets,
            limit=MAX_QUESTION_CHARS,
        ),
        "final_answer": _sanitize_text(
            final_answer,
            secrets=secrets,
            limit=MAX_FINAL_ANSWER_CHARS,
        ),
        "research_trace": _sanitize_value(steps, secrets=secrets),
    }

    target = Path(path) if path is not None else DEFAULT_TRACE_PATH
    existing = _read_existing(target)
    if max_entries > 1:
        kept = existing[-(max_entries - 1) :]
    else:
        kept = []
    entries = [*kept, record]

    target.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f"{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            for entry in entries:
                handle.write(
                    json.dumps(
                        entry,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
        temp_name = None
    except Exception:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise
    return target
