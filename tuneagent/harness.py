"""Headless Harness Bench adapter for one prompt per process."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import (
    LLMClient,
    ModelConfig,
)
from tuneagent.agent.tool_executor import (
    MusicToolExecutor,
    TOOL_DEFINITIONS,
    ToolExecutionResult,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HARNESS_KEY_ENV = "TUNEAGENT_HARNESS_TEMP_KEY"
DEFAULT_HARNESS_MODEL = "deepseek-flash"
MAX_READ_CHARS = 50000
MAX_WRITE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_FILES = 100
MAX_OUTPUT_BYTES = 12 * 1024 * 1024
MAX_TRACE_BYTES = 4 * 1024 * 1024
MAX_TRACE_STRING = 100000

_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\((https?://[^)]+)\)")
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((https?://[^)]+)\)")

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "读取本题工作目录内的 UTF-8 文本文件。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_READ_CHARS,
                    "default": 20000,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}

WRITE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": (
            "在本题工作目录内创建或覆盖 UTF-8 文本文件。"
            "需要提交产物时使用，并提供非空文件简介。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
}

LIST_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": "列出本题工作目录内可读取的普通文件。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "."},
                "recursive": {"type": "boolean", "default": False},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}

HARNESS_TOOL_DEFINITIONS = [
    READ_FILE_TOOL,
    WRITE_FILE_TOOL,
    LIST_FILES_TOOL,
    *TOOL_DEFINITIONS,
]


@dataclass(frozen=True, slots=True)
class HarnessTaskResult:
    answer: str
    outputs: list[dict[str, str]]
    trace_path: Path


class HarnessToolExecutor:
    """Add task-workspace file tools around the normal TuneAgent tools."""

    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.music_tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="auto",
        )
        self.written: dict[Path, str] = {}

    def _resolve(self, raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path must be a non-empty string")
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.workspace)
        except ValueError as error:
            raise ValueError("文件路径不能超出本题工作目录") from error
        return resolved

    def _read_file(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        path = self._resolve(str(arguments.get("path") or ""))
        max_chars = arguments.get("max_chars", 20000)
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError("read_file.max_chars 必须是整数")
        if not 1 <= max_chars <= MAX_READ_CHARS:
            raise ValueError(
                f"read_file.max_chars 必须在 1 到 {MAX_READ_CHARS} 之间"
            )
        if not path.is_file():
            raise ValueError(f"文件不存在：{path.relative_to(self.workspace)}")
        text = path.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return {
            "ok": True,
            "path": path.relative_to(self.workspace).as_posix(),
            "content": text[:max_chars],
            "truncated": truncated,
        }

    def _write_file(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        path = self._resolve(str(arguments.get("path") or ""))
        content = arguments.get("content")
        if not isinstance(content, str):
            raise ValueError("write_file.content 必须是字符串")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_WRITE_BYTES:
            raise ValueError(
                f"单个文件不能超过 {MAX_WRITE_BYTES} bytes"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        description = str(arguments.get("description") or "").strip()
        if not description:
            description = (
                f"Agent 生成文件：{path.name}"
                f"（{len(encoded)} bytes）"
            )
        self.written[path] = description
        return {
            "ok": True,
            "path": path.relative_to(self.workspace).as_posix(),
            "size_bytes": len(encoded),
        }

    def _list_files(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        directory = self._resolve(str(arguments.get("path") or "."))
        recursive = arguments.get("recursive", False)
        if not isinstance(recursive, bool):
            raise ValueError("list_files.recursive 必须是布尔值")
        if not directory.is_dir():
            raise ValueError("list_files.path 必须是目录")
        iterator = directory.rglob("*") if recursive else directory.glob("*")
        files = [
            path.relative_to(self.workspace).as_posix()
            for path in iterator
            if path.is_file()
        ][:200]
        return {"ok": True, "files": files}

    def execute(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        confirm_download: Callable[[int], bool] | None = None,
        download_progress: Any = None,
        prefer_mock: bool = False,
        media_intent: bool = False,
    ) -> ToolExecutionResult:
        if name == "read_file":
            return ToolExecutionResult(
                name=name,
                ok=True,
                content=self._read_file(arguments),
            )
        if name == "write_file":
            return ToolExecutionResult(
                name=name,
                ok=True,
                content=self._write_file(arguments),
            )
        if name == "list_files":
            return ToolExecutionResult(
                name=name,
                ok=True,
                content=self._list_files(arguments),
            )
        return self.music_tools.execute(
            name,
            arguments,
            confirm_download=confirm_download,
            download_progress=download_progress,
            prefer_mock=prefer_mock,
            media_intent=media_intent,
        )

    def check_login(self) -> dict[str, Any]:
        return self.music_tools.check_login()

    def search_music(self, *args: Any, **kwargs: Any) -> Any:
        return self.music_tools.search_music(*args, **kwargs)

    def download_song(self, *args: Any, **kwargs: Any) -> Any:
        return self.music_tools.download_song(*args, **kwargs)

    def outputs(self) -> list[dict[str, str]]:
        outputs: list[dict[str, str]] = []
        total_bytes = 0
        for path, description in sorted(self.written.items()):
            if not path.is_file():
                continue
            size = path.stat().st_size
            if len(outputs) >= MAX_OUTPUT_FILES:
                raise ValueError(
                    f"输出文件数量超过上限 {MAX_OUTPUT_FILES}"
                )
            if total_bytes + size > MAX_OUTPUT_BYTES:
                raise ValueError(
                    f"输出文件总大小超过上限 {MAX_OUTPUT_BYTES} bytes"
                )
            total_bytes += size
            outputs.append(
                {
                    "path": path.relative_to(self.workspace).as_posix(),
                    "content": description,
                }
            )
        return outputs


def resolve_model_id(baseurl: str, key: str) -> str:
    override = os.getenv("HARNESS_BENCH_MODEL", "").strip()
    if override:
        return override
    try:
        from openai import OpenAI

        client = OpenAI(
            api_key=key,
            base_url=baseurl,
            timeout=10,
            max_retries=0,
        )
        models = client.models.list()
        for model in getattr(models, "data", ()):
            model_id = str(getattr(model, "id", "") or "").strip()
            if model_id:
                return model_id
    except Exception:
        pass
    return DEFAULT_HARNESS_MODEL


def build_harness_client(baseurl: str, key: str) -> LLMClient:
    model_id = resolve_model_id(baseurl, key)
    os.environ[HARNESS_KEY_ENV] = key
    return LLMClient(
        [
            ModelConfig(
                name="harness-bench",
                model=model_id,
                base_url=baseurl,
                api_key_env=HARNESS_KEY_ENV,
                priority=10,
                temperature=0.2,
            )
        ]
    )


def _trace_value(value: Any) -> Any:
    if isinstance(value, str):
        return value[:MAX_TRACE_STRING]
    if isinstance(value, list):
        return [_trace_value(item) for item in value[:200]]
    if isinstance(value, Mapping):
        return {
            str(key): _trace_value(item)
            for key, item in list(value.items())[:200]
        }
    return value


def _attachment_placeholder(value: str, counter: list[int]) -> str:
    def image(match: re.Match[str]) -> str:
        del match
        counter[0] += 1
        return f"![附件 {counter[0]}]"

    def link(match: re.Match[str]) -> str:
        del match
        counter[0] += 1
        return f"[附件 {counter[0]}]"

    sanitized = _MARKDOWN_IMAGE.sub(image, value)
    return _MARKDOWN_LINK.sub(link, sanitized)


def build_trace(
    messages: list[dict[str, Any]],
    trace_path: Path,
) -> Path:
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    results_by_id = {
        str(message.get("tool_call_id") or ""): message.get("content")
        for message in messages
        if message.get("role") == "tool"
    }
    records: list[dict[str, Any]] = []
    base_time = int(time.time() * 1000)
    attachment_counter = [0]

    for message in messages:
        role = str(message.get("role") or "")
        if role == "tool":
            continue
        content = str(message.get("content") or "")
        trace_role = role if role in {"system", "assistant"} else "user"
        if trace_role in {"system", "user"}:
            content = _attachment_placeholder(
                content,
                attachment_counter,
            )
        records.append(
            {
                "seq": len(records),
                "turn": 0 if trace_role == "system" else 1,
                "time": base_time + len(records),
                "role": trace_role,
                "content": content,
            }
        )
        if role != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if not isinstance(function, Mapping):
                continue
            raw_arguments = function.get("arguments") or "{}"
            try:
                arguments = json.loads(str(raw_arguments))
            except json.JSONDecodeError:
                arguments = {"raw": str(raw_arguments)}
            raw_result = results_by_id.get(str(call.get("id") or ""), "")
            try:
                result = json.loads(str(raw_result))
            except (json.JSONDecodeError, TypeError):
                result = str(raw_result)
            records.append(
                {
                    "seq": len(records),
                    "turn": 1,
                    "time": base_time + len(records),
                    "role": "tool",
                    "name": str(function.get("name") or ""),
                    "arguments": _trace_value(arguments),
                    "result": _trace_value(result),
                }
            )

    if not records:
        records.append(
            {
                "seq": 0,
                "turn": 1,
                "time": base_time,
                "role": "user",
                "content": "",
            }
        )
    payload = "\n".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        for record in records
    ) + "\n"
    encoded = payload.encode("utf-8")
    if len(encoded) > MAX_TRACE_BYTES:
        raise ValueError(
            f"trace 超过上限 {MAX_TRACE_BYTES} bytes"
        )
    trace_path.write_bytes(encoded)
    return trace_path.resolve()


def run_harness_prompt(
    *,
    baseurl: str,
    key: str,
    prompt: str,
    workspace: str | Path | None = None,
    llm_client: LLMClient | None = None,
) -> HarnessTaskResult:
    task_workspace = Path(workspace or os.getcwd()).resolve()
    task_workspace.mkdir(parents=True, exist_ok=True)
    try:
        from dotenv import load_dotenv

        load_dotenv(PROJECT_ROOT / ".env", override=False)
    except ImportError:
        pass

    client = llm_client or build_harness_client(baseurl, key)
    try:
        tools = HarnessToolExecutor(task_workspace)
        engine = AgentEngine(
            client,
            tools,  # type: ignore[arg-type]
            tool_definitions=HARNESS_TOOL_DEFINITIONS,
        )
        events: list[Any] = []
        result = engine.run_turn(prompt, event_sink=events.append)
    finally:
        os.environ.pop(HARNESS_KEY_ENV, None)

    fallback_events = [
        event.message
        for event in events
        if event.kind == EventKind.OFFLINE_FALLBACK
    ]
    if fallback_events:
        raise RuntimeError(
            "模型不可用，拒绝提交离线降级结果：" + fallback_events[0]
        )

    answer = result.final_text.strip()
    if not answer:
        raise ValueError("Agent 未生成最终答案")
    if len(answer.encode("utf-8")) > 1024 * 1024:
        raise ValueError("answer 超过 1 MiB 上限")
    trace_path = build_trace(
        engine.messages,
        task_workspace / ".harness-bench" / "trace.jsonl",
    )
    return HarnessTaskResult(
        answer=answer,
        outputs=tools.outputs(),
        trace_path=trace_path,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tuneagent-harness",
        description="Headless one-prompt adapter for Harness Bench.",
    )
    parser.add_argument("--baseurl", required=True)
    parser.add_argument("--key", required=True)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prompt_parser = subparsers.add_parser("prompt")
    prompt_parser.add_argument("prompt")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        if args.command != "prompt":
            raise ValueError("仅支持 prompt 子命令")
        result = run_harness_prompt(
            baseurl=args.baseurl,
            key=args.key,
            prompt=args.prompt,
        )
        payload = {
            "answer": result.answer,
            "outputs": result.outputs,
            "trace": str(result.trace_path),
        }
        sys.stdout.write(
            "<hb_result>\n"
            + json.dumps(payload, ensure_ascii=False)
            + "\n</hb_result>\n"
        )
        return 0
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        try:
            if "args" in locals():
                message = message.replace(str(args.key), "[REDACTED]")
        except Exception:
            pass
        print(f"tuneagent-harness: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
