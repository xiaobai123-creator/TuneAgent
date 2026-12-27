"""Generic summaries for JSON/structured web responses.

The summary is intentionally content-agnostic: it reports top-level shape,
candidate item lists, numeric fields, and whether those fields actually appear
sorted. This helps the agent verify that API query parameters (sorting,
pagination) took effect instead of trusting the URL parameter name.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

MAX_STRUCTURED_SUMMARY_ARRAYS = 5
MAX_STRUCTURED_SUMMARY_KEYS = 20
MAX_STRUCTURED_NUMERIC_SAMPLE = 500
_JSON_CONTENT_HINTS = ("json",)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _summarize_dict_list(items: list[Mapping[str, Any]]) -> dict[str, Any]:
    keys: list[str] = []
    for item in items[:3]:
        for key in item.keys():
            text = str(key)
            if text not in keys:
                keys.append(text)
            if len(keys) >= MAX_STRUCTURED_SUMMARY_KEYS:
                break
        if len(keys) >= MAX_STRUCTURED_SUMMARY_KEYS:
            break
    numeric_fields: dict[str, dict[str, Any]] = {}
    for key in keys:
        values = [
            item.get(key)
            for item in items[:MAX_STRUCTURED_NUMERIC_SAMPLE]
            if _is_number(item.get(key))
        ]
        if len(values) < 2:
            continue
        descending = all(
            left >= right for left, right in zip(values, values[1:])
        )
        ascending = all(
            left <= right for left, right in zip(values, values[1:])
        )
        numeric_fields[key] = {
            "count": len(values),
            "min": min(values),
            "max": max(values),
            "descending": descending,
            "ascending": ascending,
        }
    return {
        "count": len(items),
        "keys": keys,
        "numeric_fields": numeric_fields,
        "sorted_descending_fields": [
            key
            for key, info in numeric_fields.items()
            if info["descending"] and not info["ascending"]
        ],
        "sorted_ascending_fields": [
            key
            for key, info in numeric_fields.items()
            if info["ascending"] and not info["descending"]
        ],
    }


def _collect_arrays(
    value: Any,
    *,
    path: str,
    arrays: list[dict[str, Any]],
    depth: int = 0,
) -> None:
    if len(arrays) >= MAX_STRUCTURED_SUMMARY_ARRAYS or depth > 4:
        return
    if isinstance(value, list):
        dict_items = [item for item in value if isinstance(item, Mapping)]
        if dict_items:
            arrays.append(
                {
                    "path": path or "$",
                    **_summarize_dict_list(dict_items),
                }
            )
        return
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if len(arrays) >= MAX_STRUCTURED_SUMMARY_ARRAYS:
                break
            if isinstance(nested, (Mapping, list)):
                child_path = f"{path}.{key}" if path else str(key)
                _collect_arrays(
                    nested,
                    path=child_path,
                    arrays=arrays,
                    depth=depth + 1,
                )


def summarize_structured_payload(
    text: str,
    content_type: str = "",
) -> dict[str, Any] | None:
    """Return a small JSON structure summary, or None for non-JSON payloads."""

    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    lowered_type = str(content_type or "").casefold()
    looks_json = any(hint in lowered_type for hint in _JSON_CONTENT_HINTS) or (
        stripped[0] in "[{"
    )
    if not looks_json:
        return None
    try:
        payload = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None
    summary: dict[str, Any] = {
        "root_type": (
            "list"
            if isinstance(payload, list)
            else "object"
            if isinstance(payload, Mapping)
            else type(payload).__name__
        ),
    }
    if isinstance(payload, Mapping):
        summary["top_level_keys"] = [
            str(key) for key in list(payload.keys())[:MAX_STRUCTURED_SUMMARY_KEYS]
        ]
    arrays: list[dict[str, Any]] = []
    _collect_arrays(payload, path="", arrays=arrays)
    if arrays:
        summary["arrays"] = arrays
    else:
        summary["arrays"] = []
    return summary
