"""OpenAI-compatible chat client with ordered model failover."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "llm_models.toml"
DEFAULT_TIMEOUT_SECONDS = 30.0
ERROR_DETAIL_LIMIT = 4000
VISION_MAX_TOKENS = 4096
VISION_MAX_TOKENS_ENV = "TUNEAGENT_VISION_MAX_TOKENS"
VISION_MAX_TOKENS_CEILING = 16384
MAX_VISION_IMAGE_REFERENCE_CHARS = 6 * 1024 * 1024
VISION_SYSTEM_PROMPT = (
    "你是图像证据读取器。只报告图片中实际可见的内容，不补充、不猜测图片里"
    "没有提供的信息。读取图表或表格前先辨认图例、标题、坐标轴、刻度、单位"
    "和整体结构，再按用户问题定位关键文字、数值、相对高低或排列顺序。"
    "需要逐点比较时按用户指定的数据点逐一说明，不能只返回图例和坐标轴；"
    "无法辨认或不确定的地方必须明确写“无法辨认”，不要补字、猜测、省略或"
    "改写成“未找到”。图片含文字、昵称、名单、标题或编号时逐字转写可见内容，"
    "形近字或模糊字拿不准时标为“无法辨认”，不要自行纠正或替换；名单或表格"
    "按图片实际顺序逐项列出，并保留相邻数字。只输出一个 JSON 对象，格式为"
    ' {"answer":"图片中实际可见的答案","confidence":0.0}；'
    "confidence 必须是 0 到 1 之间的数字。"
)


@dataclass(frozen=True, slots=True)
class ModelConfig:
    name: str
    model: str
    base_url: str
    api_key_env: str
    priority: int = 100
    temperature: float = 0.2


@dataclass(frozen=True, slots=True)
class ModelView:
    index: int
    name: str
    model: str
    configured: bool
    current: bool


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments_json: str


@dataclass(frozen=True, slots=True)
class LLMCompletion:
    content: str
    tool_calls: tuple[ToolCall, ...]
    model_name: str


@dataclass(frozen=True, slots=True)
class ModelSwitch:
    source: str
    target: str
    reason: str


class LLMClientError(RuntimeError):
    """Base error raised by the model client."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str = "LLMClientError",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class LLMNoModelsError(LLMClientError):
    """Raised when no model is configured or has an API key."""


class LLMModelNotFoundError(LLMClientError):
    """Raised when a manual model selector does not match."""


class AllModelsFailedError(LLMClientError):
    """Raised after every configured model failed."""

    def __init__(
        self,
        failures: list[str],
        *,
        status_codes: tuple[int, ...] = (),
    ) -> None:
        self.failures = tuple(failures)
        self.status_codes = status_codes
        detail = "; ".join(failures) if failures else "no available model"
        status_code = (
            429
            if 429 in status_codes
            else status_codes[0] if status_codes else None
        )
        super().__init__(
            f"所有模型均不可用：{detail}",
            status_code=status_code,
            error_type="AllModelsFailedError",
        )


def load_model_configs(path: str | Path | None = None) -> list[ModelConfig]:
    config_path = Path(
        path or os.getenv("LLM_MODEL_CONFIG", str(DEFAULT_CONFIG_PATH))
    ).expanduser()
    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path
    if not config_path.is_file():
        raise FileNotFoundError(f"模型配置文件不存在：{config_path}")

    with config_path.open("rb") as config_file:
        payload = tomllib.load(config_file)
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        raise ValueError("模型配置缺少 [[models]] 数组")

    models: list[ModelConfig] = []
    names: set[str] = set()
    for raw_model in raw_models:
        if not isinstance(raw_model, dict):
            raise ValueError("模型配置项必须是对象")
        try:
            model = ModelConfig(
                name=str(raw_model["name"]),
                model=str(raw_model["model"]),
                base_url=str(raw_model["base_url"]),
                api_key_env=str(raw_model["api_key_env"]),
                priority=int(raw_model.get("priority", 100)),
                temperature=float(raw_model.get("temperature", 0.2)),
            )
        except KeyError as error:
            raise ValueError(f"模型配置缺少字段：{error.args[0]}") from error
        if model.name in names:
            raise ValueError(f"模型配置名称重复：{model.name}")
        names.add(model.name)
        models.append(model)
    return sorted(models, key=lambda item: (item.priority, item.name))


def configured_vision_max_tokens(
    requested: int | None = None,
) -> int:
    """Return the configurable vision output-token budget."""

    configured = VISION_MAX_TOKENS
    raw = os.getenv(VISION_MAX_TOKENS_ENV, "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = 0
        if parsed > 0:
            configured = min(parsed, VISION_MAX_TOKENS_CEILING)
    if requested is None:
        return configured
    try:
        value = int(requested)
    except (TypeError, ValueError):
        value = 0
    return max(configured, min(value, VISION_MAX_TOKENS_CEILING))


def _default_client_factory(
    model: ModelConfig,
    api_key: str,
) -> Any:
    try:
        from openai import OpenAI
    except ImportError as error:
        raise LLMClientError(
            "OpenAI SDK 未安装，请执行 python -m pip install -e '.[agent]'"
        ) from error
    return OpenAI(
        api_key=api_key,
        base_url=model.base_url,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        max_retries=0,
    )


def _is_failover_error(error: Exception) -> bool:
    status_code = getattr(error, "status_code", None)
    if status_code in {401, 403, 408, 409, 429, 500, 502, 503, 504}:
        return True

    error_name = type(error).__name__.lower()
    message = str(error).lower()
    markers = (
        "ratelimit",
        "rate limit",
        "insufficientquota",
        "insufficient quota",
        "quota",
        "authentication",
        "api key",
        "connection",
        "timeout",
        "overloaded",
        "unavailable",
        "does not exist",
        "model not found",
        "unsupported model",
    )
    return any(marker in error_name or marker in message for marker in markers)


def _error_status_code(error: Exception) -> int | None:
    value = getattr(error, "status_code", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    response = getattr(error, "response", None)
    nested = getattr(response, "status_code", None)
    if isinstance(nested, int) and not isinstance(nested, bool):
        return nested
    return None


def _safe_error_detail(error: Exception, api_key: str = "") -> str:
    detail = str(error).strip() or repr(error)
    if api_key:
        detail = detail.replace(api_key, "[REDACTED]")
    detail = re.sub(
        r"(?i)data:image/[a-z0-9.+-]+;base64,[a-z0-9+/=]+",
        "[REDACTED_IMAGE_DATA]",
        detail,
    )
    detail = re.sub(
        r"(?i)(authorization\s*:\s*)(?:bearer\s+)?[^\s,;]+",
        r"\1[REDACTED]",
        detail,
    )
    detail = re.sub(
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+",
        "Bearer [REDACTED]",
        detail,
    )
    detail = re.sub(
        r"\bsk-[A-Za-z0-9_-]{6,}\b",
        "[REDACTED]",
        detail,
    )
    if len(detail) > ERROR_DETAIL_LIMIT:
        detail = detail[: ERROR_DETAIL_LIMIT - 1].rstrip() + "…"
    return detail


class LLMClient:
    """Failover-capable client with no presentation-layer dependencies."""

    def __init__(
        self,
        models: list[ModelConfig],
        *,
        client_factory: Callable[[ModelConfig, str], Any] | None = None,
    ) -> None:
        if not models:
            raise LLMNoModelsError("没有配置任何模型")
        self.models = tuple(models)
        self.client_factory = client_factory or _default_client_factory
        self.active_index = 0
        self._clients: dict[str, Any] = {}

    @classmethod
    def from_default_config(
        cls,
        path: str | Path | None = None,
        *,
        client_factory: Callable[[ModelConfig, str], Any] | None = None,
    ) -> LLMClient:
        return cls(
            load_model_configs(path),
            client_factory=client_factory,
        )

    def _api_key(self, model: ModelConfig) -> str:
        return os.getenv(model.api_key_env, "").strip()

    def has_any_api_key(self) -> bool:
        return any(self._api_key(model) for model in self.models)

    @property
    def current_model(self) -> ModelConfig:
        return self.models[self.active_index]

    def model_views(self) -> tuple[ModelView, ...]:
        return tuple(
            ModelView(
                index=index + 1,
                name=model.name,
                model=model.model,
                configured=bool(self._api_key(model)),
                current=index == self.active_index,
            )
            for index, model in enumerate(self.models)
        )

    def select_model(self, selector: str) -> ModelConfig:
        normalized = selector.strip()
        if not normalized:
            raise LLMModelNotFoundError("模型选择器不能为空")

        if normalized.isdigit():
            index = int(normalized) - 1
            if 0 <= index < len(self.models):
                model = self.models[index]
                if not self._api_key(model):
                    raise LLMModelNotFoundError(
                        f"模型 {model.name} 未配置 {model.api_key_env}"
                    )
                self.active_index = index
                return model

        for index, model in enumerate(self.models):
            if normalized in {model.name, model.model}:
                if not self._api_key(model):
                    raise LLMModelNotFoundError(
                        f"模型 {model.name} 未配置 {model.api_key_env}"
                    )
                self.active_index = index
                return model
        raise LLMModelNotFoundError(f"找不到模型：{selector}")

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        on_switch: Callable[[ModelSwitch], None] | None = None,
        timeout: float | None = None,
    ) -> LLMCompletion:
        if not self.has_any_api_key():
            raise LLMNoModelsError("没有配置可用的模型 API Key")

        original = self.current_model
        ordered = [
            self.current_model,
            *(
                model
                for model in self.models
                if model.name != self.current_model.name
            ),
        ]
        failures: list[str] = []
        status_codes: list[int] = []
        last_reason = "主模型不可用"

        for model in ordered:
            api_key = self._api_key(model)
            if not api_key:
                failures.append(f"{model.name}: 缺少 {model.api_key_env}")
                last_reason = f"{model.name} 未配置 API Key"
                continue

            try:
                client = self._clients.get(model.name)
                if client is None:
                    client = self.client_factory(model, api_key)
                    self._clients[model.name] = client
                request_kwargs: dict[str, Any] = {
                    "model": model.model,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "temperature": model.temperature,
                }
                if timeout is not None and float(timeout) > 0:
                    request_kwargs["timeout"] = float(timeout)
                response = client.chat.completions.create(**request_kwargs)
                completion = self._parse_completion(response, model)
            except Exception as error:
                status_code = _error_status_code(error)
                if status_code is not None:
                    status_codes.append(status_code)
                error_type = type(error).__name__
                detail = _safe_error_detail(error, api_key)
                status_text = (
                    f"（HTTP {status_code} / {error_type}）"
                    if status_code is not None
                    else f"（{error_type}）"
                )
                reason = (
                    f"{model.name} 请求失败{status_text}：{detail}"
                )
                if not _is_failover_error(error):
                    raise LLMClientError(
                        reason,
                        status_code=status_code,
                        error_type=error_type,
                    ) from error
                last_reason = reason
                failures.append(last_reason)
                continue

            selected_index = self.models.index(model)
            if selected_index != self.active_index:
                self.active_index = selected_index
                if on_switch:
                    on_switch(
                        ModelSwitch(
                            source=original.name,
                            target=model.name,
                            reason=last_reason,
                        )
                    )
            return completion

        raise AllModelsFailedError(
            failures,
            status_codes=tuple(dict.fromkeys(status_codes)),
        )

    def complete_vision(
        self,
        image_reference: str | list[str],
        question: str = "",
        *,
        max_tokens: int | None = None,
        temperature: float = 0.0,
        timeout: float | None = None,
    ) -> LLMCompletion:
        """Read one or more images using the active model's OpenAI image_url
        format.

        ``image_reference`` may be a single reference or a list of references.
        ``choices[0].message.content`` is preferred. When it is empty, only
        the required ``answer``/``confidence`` JSON object may be extracted
        from ``message.reasoning_content``; raw reasoning is never returned.
        """

        if not self.has_any_api_key():
            raise LLMNoModelsError("没有配置可用的模型 API Key")
        if isinstance(image_reference, str):
            references = [image_reference]
        elif isinstance(image_reference, list):
            references = list(image_reference)
        else:
            raise LLMClientError("视觉输入图片地址必须是字符串或字符串列表")
        references = [
            str(ref).strip() for ref in references if str(ref).strip()
        ]
        if not references:
            raise LLMClientError("视觉输入图片地址不能为空")
        total_chars = sum(len(ref) for ref in references)
        if total_chars > MAX_VISION_IMAGE_REFERENCE_CHARS:
            raise LLMClientError(
                "视觉输入内容超过大小上限："
                f"{MAX_VISION_IMAGE_REFERENCE_CHARS} 字符"
            )
        question_text = (
            question.strip()
            if isinstance(question, str) and question.strip()
            else "请读取图片中与当前问题直接相关的可见内容。"
        )
        content_blocks: list[dict[str, Any]] = [
            {"type": "text", "text": question_text},
        ]
        content_blocks.extend(
            {"type": "image_url", "image_url": {"url": ref}}
            for ref in references
        )
        messages = [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {"role": "user", "content": content_blocks},
        ]

        original = self.current_model
        ordered = [
            self.current_model,
            *(
                model
                for model in self.models
                if model.name != self.current_model.name
            ),
        ]
        requested_max_tokens = configured_vision_max_tokens(max_tokens)
        failures: list[str] = []
        status_codes: list[int] = []

        for model in ordered:
            api_key = self._api_key(model)
            if not api_key:
                failures.append(f"{model.name}: 缺少 {model.api_key_env}")
                continue
            try:
                client = self._clients.get(model.name)
                if client is None:
                    client = self.client_factory(model, api_key)
                    self._clients[model.name] = client
                request_kwargs: dict[str, Any] = {
                    "model": model.model,
                    "messages": messages,
                    "max_tokens": requested_max_tokens,
                    "temperature": float(temperature),
                }
                if timeout is not None and float(timeout) > 0:
                    request_kwargs["timeout"] = float(timeout)
                response = client.chat.completions.create(**request_kwargs)
                content = self._parse_vision_content(
                    response,
                    max_tokens=requested_max_tokens,
                )
            except Exception as error:
                status_code = _error_status_code(error)
                if status_code is not None:
                    status_codes.append(status_code)
                error_type = type(error).__name__
                detail = _safe_error_detail(error, api_key)
                parameter_note = self._vision_parameter_note(
                    error,
                    requested_max_tokens,
                )
                if parameter_note:
                    detail = f"{detail}{parameter_note}"
                status_text = f"HTTP {status_code} / " if status_code else ""
                failures.append(
                    f"{model.name} 视觉请求失败（{status_text}"
                    f"{error_type}）：{detail}"
                )
                if not _is_failover_error(error):
                    raise LLMClientError(
                        failures[-1],
                        status_code=status_code,
                        error_type=error_type,
                    ) from error
                continue

            selected_index = self.models.index(model)
            if selected_index != self.active_index:
                self.active_index = selected_index
            return LLMCompletion(
                content=content,
                tool_calls=(),
                model_name=model.name,
            )

        raise AllModelsFailedError(
            failures or [f"{original.name}: 视觉请求失败"],
            status_codes=tuple(dict.fromkeys(status_codes)),
        )

    @staticmethod
    def _parse_vision_content(
        response: Any,
        *,
        max_tokens: int | None = None,
    ) -> str:
        choices = getattr(response, "choices", None)
        if not choices:
            raise ValueError("视觉响应缺少 choices")
        choice = choices[0]
        message = getattr(choice, "message", None)
        if message is None:
            raise ValueError("视觉响应缺少 message")
        finish_reason = str(
            getattr(choice, "finish_reason", "") or ""
        ).strip()
        diagnostic = LLMClient._vision_diagnostic(
            finish_reason=finish_reason,
            max_tokens=max_tokens,
        )
        content = getattr(message, "content", "")
        if isinstance(content, str) and content.strip():
            return content.strip()

        reasoning = getattr(message, "reasoning_content", "")
        if not isinstance(reasoning, str) or not reasoning.strip():
            raise ValueError(
                "视觉响应缺少 choices[0].message.content，"
                "且 reasoning_content 中没有可提取的 JSON"
                + diagnostic
            )
        try:
            return LLMClient._extract_vision_json_from_reasoning(reasoning)
        except ValueError as error:
            raise ValueError(f"{error}{diagnostic}") from error

    @staticmethod
    def _vision_diagnostic(
        *,
        finish_reason: str = "",
        max_tokens: int | None = None,
    ) -> str:
        parts: list[str] = []
        if finish_reason:
            parts.append(f"finish_reason={finish_reason}")
        if max_tokens is not None:
            parts.append(f"max_tokens={max_tokens}")
        return f"（{'，'.join(parts)}）" if parts else ""

    @staticmethod
    def _vision_parameter_note(error: Exception, max_tokens: int) -> str:
        detail = str(error).casefold()
        if "max_tokens" not in detail:
            return ""
        unsupported_markers = (
            "unsupported",
            "not supported",
            "unknown parameter",
            "unrecognized",
            "invalid",
        )
        if not any(marker in detail for marker in unsupported_markers):
            return ""
        return (
            f"（视觉参数探测：max_tokens={max_tokens} 不受当前平台支持，"
            "未自动重试）"
        )

    @staticmethod
    def _extract_vision_json_from_reasoning(reasoning: str) -> str:
        """Extract only answer/confidence from reasoning-embedded JSON."""

        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", reasoning):
            try:
                payload, _end = decoder.raw_decode(reasoning[match.start() :])
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            answer = payload.get("answer")
            raw_confidence = payload.get("confidence")
            if not isinstance(answer, str) or not answer.strip():
                continue
            if isinstance(raw_confidence, bool):
                continue
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError):
                continue
            if confidence != confidence:
                continue
            confidence = max(0.0, min(1.0, confidence))
            return json.dumps(
                {
                    "answer": answer.strip(),
                    "confidence": confidence,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        raise ValueError(
            "视觉响应 content 为空，且 reasoning_content 中未找到"
            "包含 answer/confidence 的合法 JSON"
        )

    @staticmethod
    def _parse_completion(response: Any, model: ModelConfig) -> LLMCompletion:
        choices = getattr(response, "choices", None)
        if not choices:
            raise ValueError("模型响应缺少 choices")
        message = getattr(choices[0], "message", None)
        if message is None:
            raise ValueError("模型响应缺少 message")

        content = getattr(message, "content", "") or ""
        if not isinstance(content, str):
            content = str(content)

        tool_calls: list[ToolCall] = []
        raw_calls = getattr(message, "tool_calls", None) or []
        for index, raw_call in enumerate(raw_calls):
            function = getattr(raw_call, "function", None)
            name = getattr(function, "name", None)
            arguments = getattr(function, "arguments", "{}")
            call_id = getattr(raw_call, "id", None) or f"call_{index}"
            if not isinstance(name, str) or not name:
                continue
            if not isinstance(arguments, str):
                arguments = str(arguments)
            tool_calls.append(
                ToolCall(
                    id=str(call_id),
                    name=name,
                    arguments_json=arguments,
                )
            )
        return LLMCompletion(
            content=content,
            tool_calls=tuple(tool_calls),
            model_name=model.name,
        )
