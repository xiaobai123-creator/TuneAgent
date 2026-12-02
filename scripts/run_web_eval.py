#!/usr/bin/env python3
"""Run the locked fuzzy-web evaluation set against one DeepSeek model."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from _bootstrap import ensure_project_root_on_path

PROJECT_ROOT = ensure_project_root_on_path()

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.grounding import (
    check_grounded,
    collect_tool_urls,
    extract_urls,
    valid_content_count_from_trace,
)
from tuneagent.agent.llm_client import (
    LLMClient,
    LLMClientError,
    LLMNoModelsError,
    ModelConfig,
    load_model_configs,
)
from tuneagent.agent.tool_executor import MusicToolExecutor

DEFAULT_DATASET = PROJECT_ROOT / "tests" / "fixtures" / "web_eval_cases.json"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / "data" / "evals"
LOCKED_MODEL_ID = "deepseek-flash"
MANUAL_DIMENSIONS = ("correctness", "evidence", "citation")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run TuneAgent's real-web fuzzy evaluation set."
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--summarize",
        type=Path,
        help="Recompute summary from an existing evaluation output directory.",
    )
    return parser.parse_args()


def load_dataset(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("cases"), list):
        raise ValueError("评测题库必须包含 cases 数组")
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_case in payload["cases"]:
        if not isinstance(raw_case, dict):
            raise ValueError("评测题目必须是对象")
        case_id = str(raw_case.get("id") or "").strip()
        question = str(raw_case.get("question") or "").strip()
        if not case_id or not question:
            raise ValueError("评测题目缺少 id 或 question")
        if case_id in seen:
            raise ValueError(f"评测题目 id 重复：{case_id}")
        seen.add(case_id)
        case = dict(raw_case)
        case["id"] = case_id
        case["question"] = question
        cases.append(case)
    payload["cases"] = cases
    return payload


def _locked_model_config() -> ModelConfig:
    configs = load_model_configs(PROJECT_ROOT / "config" / "llm_models.toml")
    source = next(
        (
            config
            for config in configs
            if config.api_key_env == "DEEPSEEK_API_KEY"
        ),
        None,
    )
    if source is None:
        raise ValueError("模型配置中没有使用 DEEPSEEK_API_KEY 的模型")
    return replace(
        source,
        name=LOCKED_MODEL_ID,
        model=LOCKED_MODEL_ID,
    )


def _provider_coverage(trace: tuple[Mapping[str, Any], ...]) -> int:
    providers: set[str] = set()
    for step in trace:
        if step.get("type") != "web_search":
            continue
        diagnostics = step.get("diagnostics")
        candidates = (
            diagnostics.get("candidates")
            if isinstance(diagnostics, Mapping)
            else None
        )
        if not isinstance(candidates, list):
            continue
        for item in candidates:
            if not isinstance(item, Mapping):
                continue
            values = item.get("sources")
            if isinstance(values, list):
                providers.update(str(value) for value in values if value)
            elif item.get("source"):
                providers.add(str(item["source"]))
    return len(providers)


def _asset_urls(trace: tuple[Mapping[str, Any], ...]) -> list[str]:
    values: list[str] = []
    for step in trace:
        if step.get("type") != "web_fetch":
            continue
        raw = step.get("asset_urls")
        if not isinstance(raw, list):
            continue
        for value in raw:
            text = str(value or "").strip()
            if text and text not in values:
                values.append(text)
    return values


def _trace_counts(
    trace: tuple[Mapping[str, Any], ...],
) -> tuple[int, int, str]:
    searches = 0
    fetches = 0
    stop_reason = ""
    for step in trace:
        if step.get("type") == "web_search":
            searches += 1
        elif step.get("type") == "web_fetch":
            fetches += 1
        elif step.get("type") == "stop":
            stop_reason = str(step.get("stop_reason") or "")
    return searches, fetches, stop_reason


def run_case(
    case: Mapping[str, Any],
    llm_client: LLMClient,
    *,
    project_root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    question = str(case["question"])
    tools = MusicToolExecutor(project_root, adapter_mode="auto")
    engine = AgentEngine(llm_client, tools)
    started = time.monotonic()
    result = engine.run_turn(question)
    duration_ms = int((time.monotonic() - started) * 1000)
    trace = tuple(result.research_trace)
    searches, fetches, stop_reason = _trace_counts(trace)
    valid_count = valid_content_count_from_trace(trace)
    cited_urls = list(extract_urls(result.final_text))
    allowed_urls = collect_tool_urls(trace, question)
    violations = list(check_grounded(result.final_text, trace, question))
    assets = _asset_urls(trace)
    model_name = engine.current_model_name
    if model_name != LOCKED_MODEL_ID:
        raise AssertionError(
            f"模型锁定失败：expected={LOCKED_MODEL_ID}, actual={model_name}"
        )
    return {
        "case_id": case["id"],
        "category": str(case.get("category") or ""),
        "question": question,
        "expected": str(case.get("expected") or ""),
        "is_control": bool(case.get("is_control")),
        "requires_fetch": bool(case.get("requires_fetch")),
        "must_trigger_gate": bool(case.get("must_trigger_gate")),
        "artifact_type": str(case.get("artifact_type") or "text"),
        "model_name": model_name,
        "status": "ok",
        "duration_ms": duration_ms,
        "final_answer": result.final_text,
        "research_trace": list(trace),
        "search_calls": searches,
        "fetch_calls": fetches,
        "valid_content_count": valid_count,
        "stop_reason": stop_reason,
        "provider_coverage": _provider_coverage(trace),
        "cited_urls": cited_urls,
        "allowed_urls": sorted(allowed_urls),
        "grounding_violations": violations,
        "gate_triggered": bool(
            getattr(result, "web_gate_triggered", False)
        ),
        "gate_defied": bool(getattr(result, "gate_defied", False)),
        "asset_urls": assets,
    }


def _manual_scores(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = output_dir / "manual_scores.json"
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _score_result(
    result: Mapping[str, Any],
    manual: Mapping[str, Any] | None,
) -> dict[str, int] | None:
    if not isinstance(manual, Mapping):
        return None
    values: dict[str, int] = {}
    for dimension in MANUAL_DIMENSIONS:
        value = manual.get(dimension)
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or not 0 <= value <= 2
        ):
            return None
        values[dimension] = value
    return values


def recheck_grounding_results(
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Recompute grounding from stored answers without network calls."""

    refreshed: list[dict[str, Any]] = []
    for result in results:
        updated = dict(result)
        final_answer = updated.get("final_answer")
        trace = updated.get("research_trace")
        question = updated.get("question")
        if (
            isinstance(final_answer, str)
            and isinstance(trace, list)
            and isinstance(question, str)
        ):
            updated["grounding_violations"] = list(
                check_grounded(
                    final_answer,
                    trace,
                    question,
                    valid_content_count=(
                        updated.get("valid_content_count")
                        if isinstance(updated.get("valid_content_count"), int)
                        else None
                    ),
                )
            )
        refreshed.append(updated)
    return refreshed


def summarize_results(
    results: list[dict[str, Any]],
    manual_scores: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    scores = manual_scores or {}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    scored_totals: dict[str, list[int]] = defaultdict(list)
    for result in results:
        category = str(result.get("category") or "unknown")
        groups[category].append(result)
        groups["all"].append(result)
        if result.get("is_control"):
            groups["control"].append(result)
        manual = scores.get(str(result.get("case_id") or ""))
        score = _score_result(result, manual)
        if score is None:
            continue
        total = sum(score.values())
        scored_totals[category].append(total)
        scored_totals["all"].append(total)
        if result.get("is_control"):
            scored_totals["control"].append(total)

    group_summary: dict[str, dict[str, Any]] = {}
    for name, items in sorted(groups.items()):
        totals = scored_totals.get(name, [])
        required_fetch = [
            item for item in items if item.get("requires_fetch") is True
        ]
        media = [
            item
            for item in items
            if item.get("artifact_type") == "image_gif"
        ]
        group_summary[name] = {
            "cases": len(items),
            "errors": sum(item.get("status") != "ok" for item in items),
            "manual_scored": len(totals),
            "manual_average": (
                round(sum(totals) / len(totals), 3) if totals else None
            ),
            "valid_fetch_rate": (
                round(
                    sum(
                        int(item.get("valid_content_count", 0)) > 0
                        for item in required_fetch
                    )
                    / len(required_fetch),
                    3,
                )
                if required_fetch
                else None
            ),
            "grounding_violation_cases": sum(
                bool(item.get("grounding_violations")) for item in items
            ),
            "gate_defied_cases": sum(
                bool(item.get("gate_defied")) for item in items
            ),
            "media_candidate_rate": (
                round(
                    sum(bool(item.get("asset_urls")) for item in media)
                    / len(media),
                    3,
                )
                if media
                else None
            ),
            "average_provider_coverage": (
                round(
                    sum(
                        int(item.get("provider_coverage", 0))
                        for item in items
                    )
                    / len(items),
                    3,
                )
                if items
                else None
            ),
        }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": LOCKED_MODEL_ID,
        "groups": group_summary,
    }


def _write_review(path: Path, results: list[dict[str, Any]]) -> None:
    lines = [
        "# TuneAgent 真实联网评测人工复核",
        "",
        "每题按正确性、证据质量、引用/交付物分别填写 0～2 分。",
        "评分写入同目录 `manual_scores.json` 后运行 `--summarize`。",
        "",
    ]
    for result in results:
        lines.extend(
            [
                f"## {result['case_id']}",
                "",
                f"- 分类：`{result.get('category')}`",
                f"- 控制组：`{result.get('is_control')}`",
                f"- 问题：{result.get('question')}",
                f"- 预期：{result.get('expected')}",
                f"- 模型：`{result.get('model_name')}`",
                f"- 搜索/抓取：{result.get('search_calls')} / "
                f"{result.get('fetch_calls')}",
                f"- 有效正文：{result.get('valid_content_count')}",
                f"- Provider 覆盖：{result.get('provider_coverage')}",
                f"- Gate 触发/违背：{result.get('gate_triggered')} / "
                f"{result.get('gate_defied')}",
                f"- 引用违规：{result.get('grounding_violations')}",
                "",
                "### 最终回答",
                "",
                str(result.get("final_answer") or ""),
                "",
                "### 人工评分",
                "",
                "- correctness：",
                "- evidence：",
                "- citation：",
                "- notes：",
                "",
            ]
        )
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _write_outputs(
    output_dir: Path,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "results.jsonl").open("w", encoding="utf-8") as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")
    summary = summarize_results(results, _manual_scores(output_dir))
    (output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _write_review(output_dir / "review.md", results)
    return summary


def _load_results(output_dir: Path) -> list[dict[str, Any]]:
    path = output_dir / "results.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"找不到评测结果：{path}")
    results: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            value = json.loads(line)
            if isinstance(value, dict):
                results.append(value)
    return results


def _write_result_jsonl(
    output_dir: Path,
    results: list[dict[str, Any]],
) -> None:
    with (output_dir / "results.jsonl").open("w", encoding="utf-8") as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")


def _summarize_existing(output_dir: Path) -> int:
    results = recheck_grounding_results(_load_results(output_dir))
    _write_result_jsonl(output_dir, results)
    _write_review(output_dir / "review.md", results)
    summary = summarize_results(results, _manual_scores(output_dir))
    (output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    args = parse_args()
    if args.summarize:
        return _summarize_existing(args.summarize)

    try:
        from dotenv import load_dotenv
    except ImportError as error:
        raise RuntimeError("运行评测需要安装 python-dotenv") from error
    load_dotenv(PROJECT_ROOT / ".env", override=False)

    dataset = load_dataset(args.dataset)
    if dataset.get("status") != "locked":
        raise ValueError(
            "评测题库尚未锁定。将 fixture 的 status 改为 locked 后才能运行正式评测。"
        )
    cases = dataset["cases"]
    if args.case:
        selected = set(args.case)
        cases = [case for case in cases if case["id"] in selected]
        missing = selected - {str(case["id"]) for case in cases}
        if missing:
            raise ValueError(f"找不到评测题目：{', '.join(sorted(missing))}")
    if args.limit is not None:
        if args.limit <= 0:
            raise ValueError("--limit 必须为正整数")
        cases = cases[: args.limit]

    model = _locked_model_config()
    client = LLMClient([model])
    if not client.has_any_api_key():
        raise LLMNoModelsError(
            f"模型 {LOCKED_MODEL_ID} 缺少 {model.api_key_env}"
        )

    output_dir = args.output or (
        DEFAULT_OUTPUT_ROOT
        / datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    results: list[dict[str, Any]] = []
    for index, case in enumerate(cases, start=1):
        print(
            f"[{index}/{len(cases)}] {case['id']}",
            file=sys.stderr,
            flush=True,
        )
        try:
            result = run_case(case, client)
        except (
            AssertionError,
            LLMClientError,
            OSError,
            RuntimeError,
            ValueError,
        ) as error:
            result = {
                "case_id": case["id"],
                "category": str(case.get("category") or ""),
                "question": case["question"],
                "expected": str(case.get("expected") or ""),
                "is_control": bool(case.get("is_control")),
                "requires_fetch": bool(case.get("requires_fetch")),
                "must_trigger_gate": bool(case.get("must_trigger_gate")),
                "artifact_type": str(case.get("artifact_type") or "text"),
                "model_name": LOCKED_MODEL_ID,
                "status": "error",
                "error": f"{type(error).__name__}: {error}",
                "final_answer": "",
                "research_trace": [],
                "search_calls": 0,
                "fetch_calls": 0,
                "valid_content_count": 0,
                "provider_coverage": 0,
                "gate_triggered": False,
                "gate_defied": False,
                "asset_urls": [],
                "grounding_violations": [],
            }
        results.append(result)
        _write_outputs(output_dir, results)

    summary = _write_outputs(output_dir, results)
    print(f"评测结果：{output_dir}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        FileNotFoundError,
        LLMClientError,
        RuntimeError,
        ValueError,
    ) as error:
        print(f"run_web_eval: {error}", file=sys.stderr)
        raise SystemExit(1) from error
