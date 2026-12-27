"""UI-independent interactive agent with tools and offline fallback."""

from __future__ import annotations

import concurrent.futures
import contextvars
import inspect
import json
import re
import time
import types
from dataclasses import replace
from typing import Any, Callable, Mapping

from tuneagent.agent.events import AgentEvent, AgentTurnResult, EventKind
from tuneagent.agent.grounding import (
    check_grounded,
    collect_tool_urls,
    extract_urls,
)
from tuneagent.agent.intent_parser import IntentParseError, parse_intent
from tuneagent.agent.image_inspect import (
    DEFAULT_VISION_REQUEST_MODE,
    SUPPORTED_IMAGE_CONTENT_TYPES,
    inspect_image_evidence,
)
from tuneagent.agent.image_variants import image_url_variants
from tuneagent.agent.playbook_registry import (
    base_system_prompt,
    build_system_prompt,
    select_site_guides,
)
from tuneagent.agent.llm_client import (
    AllModelsFailedError,
    LLMClient,
    LLMClientError,
    LLMNoModelsError,
    ModelView,
)
from tuneagent.agent.research import (
    AgentLimits,
    ResearchFetchTask,
    WebResearchState,
    detect_navigation,
    normalize_research_url,
    stop_reason_message,
)
from tuneagent.agent.tool_executor import (
    TOOL_DEFINITIONS,
    MusicToolExecutor,
    SearchToolResult,
)
from tuneagent.agent.web_intent import (
    detect_image_intent,
    detect_web_intent,
    extract_user_urls,
    looks_like_image_url,
)
from tuneagent.evidence import (
    SOURCE_LABELS,
    classify_evidence_source,
    evidence_sort_key,
    normalize_evidence_source,
    search_snippet_evidence,
)
from tuneagent.platforms.web_auth import web_auth_audit
from tuneagent.platforms.web_fetch import fetch_deadline_context

EventSink = Callable[[AgentEvent], None]
ConfirmationHandler = Callable[[int], bool]
_MAIN_MODEL_TIMEOUT_SECONDS = 30.0


def _call_accepts_keyword(function: Any, keyword: str) -> bool:
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return False
    if keyword in signature.parameters:
        return True
    return any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
_OFFLINE_DOWNLOAD_PATTERN = re.compile(
    r"^\s*(?:/download|下载)\s+(\d+)\s*$",
    re.IGNORECASE,
)
_OFFLINE_WEB_PATTERN = re.compile(
    r"(?:网页|联网|新闻|实时信息|原文|来源链接|公开资料|"
    r"官方(?:发布|文档|网站)|https?://)",
    re.IGNORECASE,
)
_MAX_BATCH_FETCH_URLS = 10
_MAX_BATCH_PAGE_CHARS = 3000
_WEB_TOOL_NAMES = {"web_search", "web_fetch"}
_HTTP_URL_TOKEN = re.compile(r"https?://[^\s,，;；<>\"']+")


def _split_fetch_url_argument(value: Any) -> list[str]:
    """Accept a single URL or a comma/whitespace-separated URL batch."""

    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    tokens = _HTTP_URL_TOKEN.findall(text)
    if len(tokens) >= 2:
        ordered: list[str] = []
        for token in tokens:
            cleaned = token.rstrip(".,;，。；)）]】")
            if cleaned and cleaned not in ordered:
                ordered.append(cleaned)
        return ordered
    return [text]
_IMAGE_TOOL_NAME = "inspect_image"
_RESEARCH_TOOL_NAMES = _WEB_TOOL_NAMES | {_IMAGE_TOOL_NAME}
_MAX_TRACE_CANDIDATES = 10
_FINAL_EXCERPT_CHARS = 400
_MAX_HISTORY_MESSAGES = 40
_RECOVERY_HISTORY_MESSAGES = 12
_WEB_GATE_INSTRUCTION = (
    "该问题涉及实时或外部信息，必须先调用 web_search 检索后再回答。"
)
_GATE_DEFIED_NOTE = "注意：本回答未执行联网检索，可能不含最新信息"
_OVERCONSERVATIVE_ANSWER = re.compile(
    r"(?:无法|不能|未能|难以)(?:确定|确认|核实|给出|判断|回答|找到)"
    r"[^。！？\n]{0,30}(?:确切|精确|准确)?(?:数字|数值|答案|结果)?"
    r"|(?:没有|缺乏)(?:足够|明确)(?:证据|信息)"
    r"(?:来)?(?:确定|确认|给出|判断)"
    r"|未找到(?:确切|明确|可靠)(?:数字|数值|答案|结果)"
)
_URL_SPAN = re.compile(
    r"https?://[^\s<>\[\]()（）`*、，。；：！？“”‘’\"']+",
    re.IGNORECASE,
)
_DATE_VALUE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:"
    r"\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?"
    r"|[-/.]\d{1,2}(?:[-/.]\d{1,2})?"
    r")(?!\d)"
)
_TIME_VALUE = re.compile(
    r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!\d)"
)
_BARE_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_CITATION = re.compile(r"\[\d+\]")
_NUMBER_VALUE = re.compile(
    r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
    r"(?:\s*(?:%|％|万|亿))?(?![\d.])"
)
_QUOTED_VALUE = re.compile(r"[“\"《]([^”\"》\n]{1,60})[”\"》]")
_DATE_REQUEST = re.compile(
    r"(?:日期|哪天|哪一天|何时|什么时候|哪一年|年份|时间(?:是|为|点|戳)?|"
    r"生日|出生(?:日期|时间)?|发布(?:日期|时间)|"
    r"成立(?:日期|时间)|上线(?:日期|时间)|更新(?:日期|时间))"
)
_QUANTITY_REQUEST = re.compile(
    r"(?:多少|几个|几次|几位|几名|几条|几篇|几项|几首|几部|几台|"
    r"数量|数目|总数|个数|次数|人数|金额|价格|比例|占比|百分比|"
    r"排名|第几|第[0-9一二三四五六七八九十]+|[\u4e00-\u9fff]{1,6}数)"
)
_QUERY_FILLER = re.compile(
    r"(?:\b(?:please|what|which|who|whom|whose|when|where|"
    r"how\s+many|how\s+much|is|are|was|were|the|a|an|of|for|in|on|to|"
    r"latest|current)\b"
    r"|请查询|请检索|请搜索|请核查|请核对|请核实|请帮我|请问|麻烦|"
    r"帮我|帮忙|告诉我|想知道|了解一下|查一下|查查|看看|"
    r"一共有多少(?:个|名|人|次|首|条|篇|位|项|万|亿)?|"
    r"总共有多少(?:个|名|人|次|首|条|篇|位|项|万|亿)?|"
    r"共有多少(?:个|名|人|次|首|条|篇|位|项|万|亿)?|"
    r"有多少(?:个|名|人|次|首|条|篇|位|项|万|亿)?|"
    r"是多少(?:个|名|人|次|首|条|篇|位|项|万|亿)?|"
    r"为多少|多少个|多少名|多少人|多少次|多少首|多少条|多少篇|"
    r"多少位|多少项|多少|几个|几次|几位|"
    r"是什么|是谁|什么|哪些|哪个|哪里|哪儿|谁|何时|什么时候|"
    r"哪一年|哪一天|怎么样|怎么|如何|是否|能否|可以|是不是|有没有|"
    r"最新的?|最近的?|当前的?|目前的?|现在的?|截至|截止|"
    r"这个|那个|该用户|该人物|该地区|该页面|该条目|该|其|的|了|"
    r"吗|呢|吧|一共|总共|合计|究竟|到底|查询|检索|搜索|查找)",
    re.IGNORECASE,
)
_QUERY_ANCHOR_STOP_TERMS = {
    "信息",
    "资料",
    "内容",
    "结果",
    "答案",
    "情况",
    "问题",
    "链接",
    "网页",
    "页面",
    "搜索",
    "查询",
    "数据",
    "数字",
    "数值",
    "人物",
    "用户",
    "网友",
    "账号",
    "账户",
    "主页",
    "年份",
    "时间",
    "日期",
}
_VALUE_GAP_FILLER = re.compile(
    r"(?:共有|共计|合计|达到|显示为|记录为|约为|大约|已经|"
    r"已|有|为|是|达|约|共|计|的|了|个|名|人|次|首|条|篇|位|项|部|台)"
)
_EXPLICIT_RELATION_VALUE = re.compile(
    r"(?:名为|叫做|昵称(?:是|为)?|姓名(?:是|为)?|作者(?:是|为)?|"
    r"提出者(?:是|为)?|创作者(?:是|为)?|博主(?:是|为)?|"
    r"学历(?:是|为)?|身份(?:是|为)?)[：:\s]*"
    r"([^\s，,。；;、]{2,24})"
)
_DEGREE_EVIDENCE = re.compile(
    r"(?:大一|本科|学士|大学)[^。！？\n]{0,8}在读"
    r"|在读[^。！？\n]{0,8}(?:本科|学士|大学)"
)
_DEGREE_ABSENCE = re.compile(
    r"(?:尚未|没有|未获得|未取得|无)(?:学士)?学位"
)
_MAX_CANDIDATE_GAP = 18


def _tool_call_ids(message: Mapping[str, Any]) -> tuple[str, ...]:
    if message.get("role") != "assistant":
        return ()
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return ()
    ids: list[str] = []
    for raw_call in raw_calls:
        if not isinstance(raw_call, Mapping):
            return ()
        call_id = str(raw_call.get("id") or "").strip()
        if not call_id:
            return ()
        ids.append(call_id)
    return tuple(ids)


def _legal_history_groups(
    messages: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group messages while dropping orphan or incomplete tool exchanges."""

    groups: list[list[dict[str, Any]]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        role = str(message.get("role") or "")
        if role == "tool":
            # An orphan result has no safe parent to keep.
            index += 1
            continue

        raw_calls = message.get("tool_calls")
        call_ids = _tool_call_ids(message)
        if role == "assistant" and raw_calls and not call_ids:
            cursor = index + 1
            while (
                cursor < len(messages)
                and str(messages[cursor].get("role") or "") == "tool"
            ):
                cursor += 1
            index = cursor
            continue
        if role == "assistant" and call_ids:
            expected = set(call_ids)
            if len(expected) != len(call_ids):
                index += 1
                continue
            tool_messages: list[dict[str, Any]] = []
            cursor = index + 1
            while (
                cursor < len(messages)
                and str(messages[cursor].get("role") or "") == "tool"
            ):
                tool_messages.append(messages[cursor])
                cursor += 1
            actual_ids = {
                str(item.get("tool_call_id") or "").strip()
                for item in tool_messages
            }
            if (
                len(actual_ids) == len(tool_messages)
                and actual_ids == expected
            ):
                groups.append([message, *tool_messages])
            # Drop the entire incomplete tool exchange when invalid.
            index = cursor
            continue

        groups.append([message])
        index += 1
    return groups


def _safe_history_window(
    messages: list[dict[str, Any]],
    *,
    max_messages: int,
) -> list[dict[str, Any]]:
    if not messages:
        return []
    system_message = messages[0]
    if system_message.get("role") != "system":
        return messages[-max_messages:]

    groups = _legal_history_groups(messages[1:])
    selected: list[list[dict[str, Any]]] = []
    size = 1
    for group in reversed(groups):
        projected = size + len(group)
        if selected and projected > max_messages:
            break
        selected.insert(0, group)
        size = projected
        if size >= max_messages:
            break
    return [system_message, *[item for group in selected for item in group]]


def _web_search_status_message(content: Mapping[str, Any]) -> str:
    count = content.get("count", 0)
    provider_status = content.get("provider_status")
    if not isinstance(provider_status, dict) or not provider_status:
        source_counts = content.get("source_counts")
        if not isinstance(source_counts, dict):
            return f"已检索到 {count} 条网页结果"
        details = [
            f"{name} {value}"
            for name, value in source_counts.items()
            if isinstance(value, int) and value > 0
        ]
        return f"已检索到共 {count} 条网页结果" + (
            f"（{'；'.join(details)}）" if details else ""
        )

    labels = {
        "tavily": "Tavily",
        "deepseek": "DeepSeek",
        "bing": "Bing",
        "firecrawl": "Firecrawl",
    }
    details: list[str] = []
    for name in ("tavily", "deepseek", "bing", "firecrawl"):
        status = provider_status.get(name)
        if not isinstance(status, dict):
            continue
        label = str(status.get("label") or labels.get(name, name))
        state = str(status.get("status") or "")
        provider_count = status.get("count", 0)
        if state == "success":
            details.append(f"{label} {provider_count}")
        elif state == "empty":
            details.append(f"{label} 空结果")
        elif state == "disabled":
            details.append(f"{label} 已禁用")
        elif state == "error":
            details.append(f"{label} 不可用")
        else:
            details.append(f"{label} {provider_count}")
    suffix = "；".join(details)
    return f"已检索到共 {count} 条网页结果" + (
        f"（{suffix}）" if suffix else ""
    )


SYSTEM_PROMPT = base_system_prompt()


class AgentEngine:
    """Run model/tool turns and emit presentation-neutral events."""

    def __init__(
        self,
        llm_client: LLMClient | None,
        tools: MusicToolExecutor,
        *,
        max_tool_rounds: int | None = None,
        limits: AgentLimits | None = None,
        tool_definitions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.llm_client = llm_client
        self.tools = tools
        self.limits = limits or AgentLimits()
        if max_tool_rounds is not None:
            self.limits = replace(
                self.limits,
                max_tool_rounds=max_tool_rounds,
            )
        self.max_tool_rounds = self.limits.max_tool_rounds
        self.tool_definitions = list(tool_definitions or TOOL_DEFINITIONS)
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]
        self.session_tool_urls: set[str] = set()
        self.active_playbooks: tuple[str, ...] = ()
        self.active_site_guides: tuple[str, ...] = ()

    def reset_conversation(self) -> None:
        """Reset the conversation so the next turn starts fresh."""
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.session_tool_urls = set()
        self.active_playbooks = ()
        self.active_site_guides = ()

    def _turn_extra_constraints(self) -> str:
        if self.limits.max_web_searches_per_round is None:
            return ""
        return (
            "Harness 搜索调度策略：同一条 assistant 消息每轮最多新增 "
            f"{self.limits.max_web_searches_per_round} 个 web_search；"
            "同轮后续搜索直接复用已有结果并跳过，不消耗搜索额度。"
        )

    @property
    def online(self) -> bool:
        return self.llm_client is not None and self.llm_client.has_any_api_key()

    @property
    def current_model_name(self) -> str:
        if self.llm_client is None or not self.llm_client.has_any_api_key():
            return "离线规则模式"
        return self.llm_client.current_model.name

    def model_views(self) -> tuple[ModelView, ...]:
        if self.llm_client is None:
            return ()
        return self.llm_client.model_views()

    def switch_model(self, selector: str) -> str:
        if self.llm_client is None:
            raise LLMClientError("当前没有加载任何在线模型")
        return self.llm_client.select_model(selector).name

    def check_login(self) -> dict[str, Any]:
        return self.tools.check_login()

    def run_turn(
        self,
        user_text: str,
        *,
        event_sink: EventSink | None = None,
        confirm_download: ConfirmationHandler | None = None,
        hard_deadline_monotonic: float | None = None,
    ) -> AgentTurnResult:
        events: list[AgentEvent] = []

        def emit(
            kind: EventKind,
            message: str = "",
            data: dict[str, Any] | None = None,
        ) -> None:
            event = AgentEvent(kind=kind, message=message, data=data or {})
            events.append(event)
            if event_sink:
                event_sink(event)

        normalized_text = user_text.strip()
        if not normalized_text:
            message = "请输入搜索或下载请求"
            emit(EventKind.ERROR, message)
            emit(EventKind.ASSISTANT_MESSAGE, message)
            return AgentTurnResult(
                final_text=message,
                events=tuple(events),
            )

        if not self.online:
            emit(
                EventKind.OFFLINE_FALLBACK,
                "未配置可用 API Key，已进入离线规则模式",
            )
            result = self._offline_turn(
                normalized_text,
                emit,
                confirm_download,
            )
            return AgentTurnResult(final_text=result, events=tuple(events))

        image_intent = detect_image_intent(normalized_text)
        web_intent = detect_web_intent(normalized_text)
        system_content, active_playbooks = build_system_prompt(
            normalized_text,
            web_intent=web_intent,
            image_intent=image_intent,
            extra_constraints=self._turn_extra_constraints(),
        )
        self.active_playbooks = active_playbooks
        self.active_site_guides = tuple(
            guide.playbook_id
            for guide in select_site_guides(normalized_text)
        )
        self.messages[0] = {"role": "system", "content": system_content}
        self.messages.append({"role": "user", "content": normalized_text})
        research = WebResearchState(
            limits=self.limits,
            goal=normalized_text,
            hard_deadline_monotonic=hard_deadline_monotonic,
        )
        user_urls = extract_user_urls(normalized_text)
        research.observe_user_urls(user_urls)
        for user_url in user_urls:
            research.observe_social_post_url(user_url)
            if image_intent or looks_like_image_url(user_url):
                research.observe_image_candidate(user_url, "user")
        tool_outcomes: list[tuple[str, dict[str, Any]]] = []
        web_gate_triggered = False
        gate_defied = False
        web_tool_called = False
        grounding_violations: tuple[str, ...] = ()
        tool_round_budget = self.limits.max_tool_rounds - (
            1 if self.limits.reserve_final_model_call else 0
        )

        for _round in range(self.limits.max_tool_rounds):
            if (
                self.limits.reserve_final_model_call
                and (
                    _round >= self.limits.max_tool_rounds - 1
                    or research.total_model_calls()
                    >= self.limits.max_tool_rounds - 1
                )
            ):
                text, grounding_violations = self._finalize_turn(
                    research,
                    tool_outcomes,
                    emit,
                    user_text=normalized_text,
                    reason="reserved_final_answer",
                    try_model=True,
                )
                self._remember_tool_urls(research.trace())
                return AgentTurnResult(
                    final_text=text,
                    events=tuple(events),
                    research_trace=research.trace(),
                    active_playbooks=self.active_playbooks,
                    active_site_guides=self.active_site_guides,
                    web_gate_triggered=web_gate_triggered,
                    gate_defied=gate_defied,
                    grounding_violations=grounding_violations,
                )

            if research.time_exceeded():
                text, grounding_violations = self._finalize_turn(
                    research,
                    tool_outcomes,
                    emit,
                    user_text=normalized_text,
                    reason="time_limit",
                    try_model=True,
                )
                self._remember_tool_urls(research.trace())
                return AgentTurnResult(
                    final_text=text,
                    events=tuple(events),
                    research_trace=research.trace(),
                    active_playbooks=self.active_playbooks,
                    active_site_guides=self.active_site_guides,
                    web_gate_triggered=web_gate_triggered,
                    gate_defied=gate_defied,
                    grounding_violations=grounding_violations,
                )

            research.register_model_call()
            research.tool_rounds_remaining = max(
                0,
                tool_round_budget - research.total_model_calls(),
            )
            try:
                completion = self._complete_with_recovery(
                    self.tool_definitions,
                    emit,
                    timeout=_MAIN_MODEL_TIMEOUT_SECONDS,
                    deadline_monotonic=research.deadline_monotonic,
                )
            except (AllModelsFailedError, LLMNoModelsError, LLMClientError) as error:
                if research.steps or research.search_calls or research.fetch_calls:
                    rate_limited = self._is_rate_limit_error(error)
                    if rate_limited:
                        emit(
                            EventKind.STATUS,
                            "模型调用达到平台上限，使用已有工具结果收尾。",
                            {"rate_limited": True},
                        )
                    else:
                        emit(
                            EventKind.OFFLINE_FALLBACK,
                            "在线模型不可用，使用已有检索结果摘要："
                            f"{error}",
                        )
                    text, grounding_violations = self._finalize_turn(
                        research,
                        tool_outcomes,
                        emit,
                        user_text=normalized_text,
                        reason=(
                            "rate_limited"
                            if rate_limited
                            else "model_unavailable"
                        ),
                        try_model=False,
                        note=str(error),
                    )
                else:
                    emit(
                        EventKind.OFFLINE_FALLBACK,
                        f"在线模型不可用，已降级为离线规则模式：{error}",
                    )
                    text = self._offline_turn(
                        normalized_text,
                        emit,
                        confirm_download,
                    )
                    self.messages.append(
                        {"role": "assistant", "content": text}
                    )
                    self._trim_history()
                self._remember_tool_urls(research.trace())
                return AgentTurnResult(
                    final_text=text,
                    events=tuple(events),
                    research_trace=research.trace(),
                    active_playbooks=self.active_playbooks,
                    active_site_guides=self.active_site_guides,
                    web_gate_triggered=web_gate_triggered,
                    gate_defied=gate_defied,
                    grounding_violations=grounding_violations,
                )

            if completion.tool_calls:
                if any(
                    call.name in _RESEARCH_TOOL_NAMES
                    for call in completion.tool_calls
                ):
                    web_tool_called = True
                self.messages.append(
                    {
                        "role": "assistant",
                        "content": completion.content or "",
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": call.arguments_json,
                                },
                            }
                            for call in completion.tool_calls
                        ],
                    }
                )
                continue_reason = self._continue_reason(
                    completion.content,
                    research,
                )
                new_searches_in_round = 0
                search_limit_hit = False
                batch_had_fetch_or_image = False
                round_calls = list(completion.tool_calls)
                call_index = 0
                while call_index < len(round_calls):
                    call = round_calls[call_index]
                    if call.name == "web_fetch":
                        group_end = call_index + 1
                        while (
                            group_end < len(round_calls)
                            and round_calls[group_end].name == "web_fetch"
                        ):
                            group_end += 1
                        fetch_group = round_calls[call_index:group_end]
                        if len(fetch_group) > 1:
                            batch_results = self._execute_web_fetch_batch(
                                fetch_group,
                                research,
                                emit,
                                continue_reason,
                                media_intent=(
                                    "artifact" in web_intent.categories
                                ),
                            )
                            for batch_call, content in batch_results:
                                if isinstance(content, Mapping):
                                    if content.get("blocked") == "max_searches":
                                        search_limit_hit = True
                                    elif (
                                        batch_call.name == "web_fetch"
                                        and not content.get("blocked")
                                    ):
                                        batch_had_fetch_or_image = True
                                tool_outcomes.append(
                                    (batch_call.name, content)
                                )
                                self.messages.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": batch_call.id,
                                        "content": json.dumps(
                                            content,
                                            ensure_ascii=False,
                                        ),
                                    }
                                )
                            call_index = group_end
                            continue
                    emit(
                        EventKind.TOOL_STARTED,
                        f"调用工具：{call.name}",
                        {"tool": call.name},
                    )
                    searches_before_call = research.search_calls
                    content = self._execute_tool_call(
                        call,
                        research,
                        emit,
                        confirm_download,
                        continue_reason,
                        media_intent=(
                            "artifact" in web_intent.categories
                        ),
                        user_text=normalized_text,
                        image_intent=image_intent,
                        new_searches_in_round=new_searches_in_round,
                    )
                    if research.search_calls > searches_before_call:
                        new_searches_in_round += 1
                    if isinstance(content, Mapping):
                        if content.get("blocked") == "max_searches":
                            search_limit_hit = True
                        elif (
                            call.name in {"web_fetch", _IMAGE_TOOL_NAME}
                            and not content.get("blocked")
                        ):
                            batch_had_fetch_or_image = True
                    tool_outcomes.append((call.name, content))
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(content, ensure_ascii=False),
                        }
                    )
                    call_index += 1
                if research.stop_reason:
                    break
                if search_limit_hit and not batch_had_fetch_or_image:
                    research.set_stop_reason("max_searches")
                    break
                continue

            final_text = completion.content.strip()
            if not final_text:
                final_text = "请求已处理完成。"

            if (
                web_intent.required
                and not web_tool_called
                and not web_gate_triggered
            ):
                web_gate_triggered = True
                self.messages.append(
                    {"role": "assistant", "content": completion.content or ""}
                )
                self.messages.append(
                    {"role": "user", "content": _WEB_GATE_INSTRUCTION}
                )
                emit(
                    EventKind.STATUS,
                    "意图门：该问题必须执行联网检索，已要求模型先调用工具。",
                    {"web_gate_triggered": True},
                )
                continue

            if (
                web_intent.required
                and web_gate_triggered
                and not web_tool_called
            ):
                gate_defied = True
                emit(
                    EventKind.STATUS,
                    "模型仍未执行联网检索，按一次性意图门规则结束。",
                    {"gate_defied": True},
                )

            if research.steps:
                message = self._model_finished_message(research)
                step = research.finish_step("model_finished", message)
                emit(
                    EventKind.STATUS,
                    f"检索停止：{message}"
                    f"（搜索 {research.search_calls} 次，"
                    f"抓取 {research.fetch_calls} 次，"
                    f"有效正文 {research.valid_content_count} 篇）",
                    {"web_research": step},
                )
            final_text = self._apply_answer_strategy(
                normalized_text,
                final_text,
                tool_outcomes,
                research,
                emit,
            )
            final_text, grounding_violations = self._apply_grounding(
                normalized_text,
                final_text,
                research,
                emit,
            )
            final_text = self._append_visual_diagnostic_note(
                final_text,
                tool_outcomes,
            )
            final_text = self._append_evidence_inventory(
                final_text,
                tool_outcomes,
            )
            if gate_defied:
                final_text = self._append_note(final_text, _GATE_DEFIED_NOTE)
            self.messages.append({"role": "assistant", "content": final_text})
            self._trim_history()
            self._remember_tool_urls(research.trace())
            emit(EventKind.ASSISTANT_MESSAGE, final_text)
            return AgentTurnResult(
                final_text=final_text,
                events=tuple(events),
                research_trace=research.trace(),
                active_playbooks=self.active_playbooks,
                active_site_guides=self.active_site_guides,
                web_gate_triggered=web_gate_triggered,
                gate_defied=gate_defied,
                grounding_violations=grounding_violations,
            )

        text, grounding_violations = self._finalize_turn(
            research,
            tool_outcomes,
            emit,
            user_text=normalized_text,
            reason=research.stop_reason or "max_rounds",
            try_model=True,
        )
        self._remember_tool_urls(research.trace())
        return AgentTurnResult(
            final_text=text,
            events=tuple(events),
            research_trace=research.trace(),
            active_playbooks=self.active_playbooks,
            active_site_guides=self.active_site_guides,
            web_gate_triggered=web_gate_triggered,
            gate_defied=gate_defied,
            grounding_violations=grounding_violations,
        )

    def _complete_with_recovery(
        self,
        tools: list[dict[str, Any]],
        emit: Callable[..., None],
        *,
        timeout: float | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any:
        assert self.llm_client is not None

        def on_switch(switch: Any) -> None:
            emit(
                EventKind.MODEL_SWITCH,
                f"模型已自动切换：{switch.source} -> {switch.target}",
                {
                    "source": switch.source,
                    "target": switch.target,
                    "reason": switch.reason,
                },
            )

        def attempt_timeout() -> float | None:
            cap = timeout
            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0.2:
                    raise LLMClientError(
                        "已到达本轮模型调用截止时间，停止继续请求模型"
                    )
                cap = (
                    remaining - 0.1
                    if cap is None
                    else min(float(cap), remaining - 0.1)
                )
            if cap is None:
                return None
            return max(0.2, float(cap))

        def call_model() -> Any:
            assert self.llm_client is not None
            request_timeout = attempt_timeout()
            complete = self.llm_client.complete
            kwargs: dict[str, Any] = {"on_switch": on_switch}
            if request_timeout is not None and _call_accepts_keyword(
                complete, "timeout"
            ):
                kwargs["timeout"] = request_timeout
            return complete(self.messages, tools, **kwargs)

        try:
            return call_model()
        except LLMClientError as error:
            if not self._is_bad_request_error(error):
                raise
            self.messages = _safe_history_window(
                self.messages,
                max_messages=_RECOVERY_HISTORY_MESSAGES,
            )
            emit(
                EventKind.STATUS,
                "检测到 HTTP 400，已重建安全会话历史并重试一次。",
                {
                    "bad_request_recovery": True,
                    "error": str(error),
                },
            )
            return call_model()

    @staticmethod
    def _is_bad_request_error(error: LLMClientError) -> bool:
        status_code = getattr(error, "status_code", None)
        if status_code == 400:
            return True
        error_type = str(getattr(error, "error_type", "")).casefold()
        return error_type == "badrequesterror"

    @staticmethod
    def _is_rate_limit_error(error: Exception) -> bool:
        status_codes = getattr(error, "status_codes", ())
        if isinstance(status_codes, tuple) and 429 in status_codes:
            return True
        return getattr(error, "status_code", None) == 429 or "HTTP 429" in str(
            error
        )

    def _finalization_model_timeout(
        self,
        research: WebResearchState,
    ) -> float | None:
        cap = max(0.2, float(self.limits.finalization_timeout_seconds))
        hard_remaining = research.hard_remaining_seconds()
        if hard_remaining is None:
            return cap
        min_required = max(0.0, float(self.limits.min_finalization_seconds))
        if hard_remaining <= min_required:
            return None
        return max(0.2, min(cap, hard_remaining - min_required))

    def _grounding_model_timeout(
        self,
        research: WebResearchState,
    ) -> float | None:
        cap = max(0.2, float(self.limits.grounding_timeout_seconds))
        hard_remaining = research.hard_remaining_seconds()
        if hard_remaining is None:
            return cap
        min_required = max(0.0, float(self.limits.min_grounding_seconds))
        if hard_remaining <= min_required:
            return None
        return max(0.2, min(cap, hard_remaining - 3.0))

    def _execute_tool_call(
        self,
        call: Any,
        research: WebResearchState,
        emit: Callable[..., None],
        confirm_download: ConfirmationHandler | None,
        continue_reason: str,
        *,
        media_intent: bool = False,
        user_text: str = "",
        image_intent: bool = False,
        new_searches_in_round: int = 0,
    ) -> dict[str, Any]:
        try:
            arguments = json.loads(call.arguments_json)
            if not isinstance(arguments, dict):
                raise ValueError("工具参数必须是 JSON 对象")
        except (json.JSONDecodeError, ValueError) as error:
            content = {
                "ok": False,
                "error": f"{type(error).__name__}: {error}",
                "research": research.budget_context(),
            }
            emit(EventKind.ERROR, f"工具参数解析失败：{error}")
            return content

        if call.name == "web_fetch":
            raw_urls = arguments.get("urls")
            single_url = arguments.get("url")
            batch_urls: list[str] = []
            for item in _split_fetch_url_argument(single_url):
                if item not in batch_urls:
                    batch_urls.append(item)
            if isinstance(raw_urls, list):
                for item in raw_urls:
                    for value in _split_fetch_url_argument(item):
                        if value not in batch_urls:
                            batch_urls.append(value)
            if len(batch_urls) > 1:
                return self._execute_web_fetch_urls_batch(
                    call,
                    batch_urls,
                    arguments,
                    research,
                    emit,
                    confirm_download,
                    continue_reason,
                    media_intent=media_intent,
                    user_text=user_text,
                    image_intent=image_intent,
                    new_searches_in_round=new_searches_in_round,
                )
            if len(batch_urls) == 1 and not (
                isinstance(single_url, str) and single_url.strip()
            ):
                arguments["url"] = batch_urls[0]
            elif not batch_urls:
                return {
                    "ok": False,
                    "error": "web_fetch 需要提供 url 或至少一个非空字符串的 urls",
                    "blocked": "invalid_url",
                    "research": research.budget_context(),
                }

        if call.name == _IMAGE_TOOL_NAME:
            return self._execute_inspect_image(
                arguments,
                research,
                emit,
                continue_reason,
                user_text=user_text,
                image_intent=image_intent,
            )

        blocked_reason, blocked_code, blocked_details = self._blocked_web_call(
            call.name,
            arguments,
            research,
            new_searches_in_round=new_searches_in_round,
            allow_undiscovered_single=True,
        )
        if blocked_reason:
            content = {
                "ok": False,
                "error": blocked_reason,
                "blocked": blocked_code,
                "research": research.budget_context(),
            }
            cached_outcome = blocked_details.get("cached_outcome")
            if isinstance(cached_outcome, Mapping):
                content["cache_hit"] = True
                content["cached_outcome"] = dict(cached_outcome)
            if call.name in _WEB_TOOL_NAMES:
                self._record_blocked_web_step(
                    research,
                    emit,
                    call.name,
                    arguments,
                    blocked_reason,
                    blocked_code,
                    continue_reason,
                    cache_summary=(
                        cached_outcome
                        if isinstance(cached_outcome, Mapping)
                        else None
                    ),
                )
            elif blocked_code == "time_limit":
                emit(EventKind.STATUS, blocked_reason)
            return content

        fetch_task: ResearchFetchTask | None = None
        if call.name == "web_fetch":
            fetch_task = research.create_fetch_task(
                str(arguments.get("url") or ""),
                provenance=str(
                    blocked_details.get("provenance")
                    or "explicit_tool"
                ),
                execution_mode="single",
                batch_size=1,
            )

        started = time.perf_counter()
        tool_result = None
        fetch_attempts: list[dict[str, Any]] = []
        try:
            if call.name == "web_fetch":
                research.wait_for_fetch_slot(
                    str(arguments.get("url") or "")
                )
                with fetch_deadline_context(
                    research.deadline_monotonic,
                    max_fetch_seconds=research.limits.max_fetch_seconds,
                    attempt_log=fetch_attempts,
                ):
                    tool_result = self.tools.execute(
                        call.name,
                        arguments,
                        confirm_download=confirm_download,
                        media_intent=media_intent,
                    )
            else:
                tool_result = self.tools.execute(
                    call.name,
                    arguments,
                    confirm_download=confirm_download,
                    download_progress=lambda downloaded, total: emit(
                        EventKind.DOWNLOAD_PROGRESS,
                        "正在下载",
                        {
                            "downloaded": downloaded,
                            "total": total,
                        },
                    ),
                    media_intent=media_intent,
                )
            content = dict(tool_result.content)
        except (
            json.JSONDecodeError,
            OSError,
            RuntimeError,
            ValueError,
        ) as error:
            if research.time_exceeded():
                research.set_stop_reason("time_limit")
            content = {
                "ok": False,
                "error": f"{type(error).__name__}: {error}",
            }
            emit(EventKind.ERROR, f"工具参数或执行失败：{error}")
        else:
            if (
                call.name in {
                    "search_music",
                    "check_song_access",
                    "web_search",
                    "web_fetch",
                }
                and content.get("ok") is not True
            ):
                error_detail = str(
                    content.get("error") or "工具未返回结果"
                )
                emit(
                    EventKind.ERROR,
                    f"{call.name} 失败：{error_detail}",
                )
            if (
                call.name == "check_song_access"
                and content.get("ok") is True
            ):
                results = content.get("results")
                accessible_count = (
                    sum(
                        1
                        for item in results
                        if isinstance(item, dict)
                        and item.get("accessible") is True
                    )
                    if isinstance(results, list)
                    else 0
                )
                emit(
                    EventKind.STATUS,
                    "权限检测完成："
                    f"{accessible_count}/{len(results or [])} 首"
                    "当前账号标准音质可下载",
                )
            if tool_result is not None:
                self._emit_tool_result(emit, tool_result)
        if call.name == "web_fetch" and fetch_attempts:
            content["fetch_diagnostics"] = [dict(item) for item in fetch_attempts]

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if call.name == "web_search":
            self._record_search_step(
                research,
                emit,
                content,
                str(arguments.get("query") or ""),
                elapsed_ms,
                continue_reason,
            )
        elif call.name == "web_fetch":
            self._record_fetch_step(
                research,
                emit,
                content,
                str(arguments.get("url") or ""),
                elapsed_ms,
                continue_reason,
                task=fetch_task,
            )
        content["research"] = research.budget_context()
        return content

    def _execute_web_fetch_batch(
        self,
        calls: list[Any],
        research: WebResearchState,
        emit: Callable[..., None],
        continue_reason: str,
        *,
        media_intent: bool,
    ) -> list[tuple[Any, dict[str, Any]]]:
        """Schedule one assistant round's discovered fetch URLs together."""

        group_size = len(calls)
        prepared: list[dict[str, Any]] = []
        group_seen_urls: set[str] = set()
        for call in calls:
            emit(
                EventKind.TOOL_STARTED,
                f"调用工具：{call.name}",
                {"tool": call.name},
            )
            try:
                arguments = json.loads(call.arguments_json)
                if not isinstance(arguments, dict):
                    raise ValueError("工具参数必须是 JSON 对象")
            except (json.JSONDecodeError, ValueError) as error:
                prepared.append(
                    {
                        "call": call,
                        "state": "parse_error",
                        "error": f"{type(error).__name__}: {error}",
                    }
                )
                continue
            normalized_group_url = normalize_research_url(
                str(arguments.get("url") or "")
            )
            if (
                normalized_group_url
                and normalized_group_url in group_seen_urls
            ):
                prepared.append(
                    {
                        "call": call,
                        "state": "blocked",
                        "arguments": arguments,
                        "reason": (
                            "同一 URL 已在本轮研究队列中安排抓取，"
                            "未重复请求："
                            f"{normalized_group_url}"
                        ),
                        "code": "duplicate_url",
                        "details": {},
                    }
                )
                continue
            if normalized_group_url:
                group_seen_urls.add(normalized_group_url)
            blocked_reason, blocked_code, blocked_details = (
                self._blocked_web_call(
                    "web_fetch",
                    arguments,
                    research,
                    # An explicit model tool argument remains allowed when no
                    # provenance exists; known-but-irrelevant candidates are
                    # still excluded below in fetch_candidate_reason.
                    allow_undiscovered_single=True,
                )
            )
            if blocked_reason:
                prepared.append(
                    {
                        "call": call,
                        "state": "blocked",
                        "arguments": arguments,
                        "reason": blocked_reason,
                        "code": blocked_code,
                        "details": blocked_details,
                    }
                )
                continue
            task = research.create_fetch_task(
                str(arguments.get("url") or ""),
                provenance=str(
                    blocked_details.get("provenance")
                    or "discovered"
                ),
                execution_mode="parallel",
                batch_size=group_size,
            )
            prepared.append(
                {
                    "call": call,
                    "state": "ready",
                    "arguments": arguments,
                    "task": task,
                }
            )

        ready_indices = [
            index
            for index, item in enumerate(prepared)
            if item["state"] == "ready"
        ]
        execution_results: dict[int, dict[str, Any]] = {}
        if ready_indices:
            max_workers = min(
                len(ready_indices),
                max(1, int(research.limits.max_parallel_fetches)),
            )
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="tuneagent-web-fetch",
            ) as executor:
                futures: dict[int, concurrent.futures.Future] = {}
                for index in ready_indices:
                    item = prepared[index]
                    request_context = contextvars.copy_context()
                    futures[index] = executor.submit(
                        request_context.run,
                        self._run_queued_fetch,
                        item["arguments"],
                        research,
                        media_intent=media_intent,
                    )
                for index, future in futures.items():
                    try:
                        execution_results[index] = future.result()
                    except Exception as error:
                        execution_results[index] = {
                            "content": {
                                "ok": False,
                                "error": (
                                    f"{type(error).__name__}: {error}"
                                ),
                            },
                            "tool_result": None,
                            "elapsed_ms": 0,
                        }

        outcomes: list[tuple[Any, dict[str, Any]]] = []
        for index, item in enumerate(prepared):
            call = item["call"]
            if item["state"] == "parse_error":
                content = {
                    "ok": False,
                    "error": item["error"],
                    "research": research.budget_context(),
                }
                emit(
                    EventKind.ERROR,
                    f"工具参数解析失败：{item['error']}",
                )
                outcomes.append((call, content))
                continue

            if item["state"] == "blocked":
                arguments = item["arguments"]
                content: dict[str, Any] = {
                    "ok": False,
                    "error": item["reason"],
                    "blocked": item["code"],
                    "research": research.budget_context(),
                }
                details = item["details"]
                cached_outcome = (
                    details.get("cached_outcome")
                    if isinstance(details, Mapping)
                    else None
                )
                if isinstance(cached_outcome, Mapping):
                    content["cache_hit"] = True
                    content["cached_outcome"] = dict(cached_outcome)
                self._record_blocked_web_step(
                    research,
                    emit,
                    call.name,
                    arguments,
                    item["reason"],
                    item["code"],
                    continue_reason,
                    cache_summary=(
                        cached_outcome
                        if isinstance(cached_outcome, Mapping)
                        else None
                    ),
                )
                outcomes.append((call, content))
                continue

            result = execution_results.get(index, {})
            tool_result = result.get("tool_result")
            content = dict(result.get("content") or {"ok": False})
            elapsed_ms = int(result.get("elapsed_ms") or 0)
            if content.get("ok") is not True:
                emit(
                    EventKind.ERROR,
                    "web_fetch 失败："
                    f"{content.get('error') or '工具未返回结果'}",
                )
                if research.time_exceeded():
                    research.set_stop_reason("time_limit")
            if tool_result is not None:
                self._emit_tool_result(emit, tool_result)
            self._record_fetch_step(
                research,
                emit,
                content,
                str(item["arguments"].get("url") or ""),
                elapsed_ms,
                continue_reason,
                task=item["task"],
            )
            content["research"] = research.budget_context()
            outcomes.append((call, content))
        return outcomes

    def _execute_web_fetch_urls_batch(
        self,
        call: Any,
        urls: list[str],
        arguments: Mapping[str, Any],
        research: WebResearchState,
        emit: Callable[..., None],
        confirm_download: ConfirmationHandler | None,
        continue_reason: str,
        *,
        media_intent: bool,
        user_text: str,
        image_intent: bool,
        new_searches_in_round: int,
    ) -> dict[str, Any]:
        """Fetch multiple requested pages within one tool call.

        Each page still follows normal budget, dedupe, safety, host-health, and
        step-recording rules; the outer result aggregates page summaries and
        readable text so a batch of pagination URLs consumes one model tool
        round while preserving per-page evidence and diagnostics.
        """

        selected_urls = urls[:_MAX_BATCH_FETCH_URLS]
        requested_max_chars = arguments.get("max_chars", 8000)
        if (
            not isinstance(requested_max_chars, int)
            or isinstance(requested_max_chars, bool)
            or requested_max_chars < 1
        ):
            requested_max_chars = 8000
        per_page_chars = max(
            500,
            min(requested_max_chars, _MAX_BATCH_PAGE_CHARS),
        )
        pages: list[dict[str, Any]] = []
        combined_parts: list[str] = []
        all_assets: list[dict[str, Any]] = []
        verified_assets: list[str] = []
        for index, url in enumerate(selected_urls, start=1):
            sub_call = types.SimpleNamespace(
                id=f"{getattr(call, 'id', 'fetch')}:page-{index}",
                name="web_fetch",
                arguments_json=json.dumps(
                    {"url": url, "max_chars": per_page_chars},
                    ensure_ascii=False,
                ),
            )
            content = self._execute_tool_call(
                sub_call,
                research,
                emit,
                confirm_download,
                continue_reason,
                media_intent=media_intent,
                user_text=user_text,
                image_intent=image_intent,
                new_searches_in_round=new_searches_in_round,
            )
            ok = content.get("ok") is True and not content.get("blocked")
            page_content = str(content.get("content") or "")
            title = str(content.get("title") or "")
            final_url = str(content.get("final_url") or content.get("url") or url)
            page_summary = {
                "index": index,
                "url": url,
                "final_url": final_url,
                "ok": ok,
                "blocked": str(content.get("blocked") or ""),
                "title": title,
                "content_chars": len(page_content),
                "error": str(content.get("error") or ""),
                "renderer": str(content.get("renderer") or ""),
                "truncated": bool(content.get("truncated")),
            }
            pages.append(page_summary)
            if ok and page_content.strip():
                header = f"## 页面 {index}"
                if title:
                    header += f"：{title}"
                header += f"（{final_url}）"
                combined_parts.append(header + "\n" + page_content)
            raw_assets = content.get("assets")
            if isinstance(raw_assets, list):
                all_assets.extend(
                    dict(item)
                    for item in raw_assets
                    if isinstance(item, Mapping)
                )
            raw_verified = content.get("verified_asset_urls")
            if isinstance(raw_verified, list):
                for item in raw_verified:
                    if isinstance(item, str) and item not in verified_assets:
                        verified_assets.append(item)

        successful = [page for page in pages if page["ok"]]
        errors = [
            f"{page['url']}: {page['blocked'] or page['error'] or '失败'}"
            for page in pages
            if not page["ok"]
        ]
        first_success = next(
            (page for page in pages if page["ok"]),
            pages[0] if pages else {},
        )
        return {
            "ok": bool(successful),
            "batch": True,
            "url": urls[0],
            "final_url": str(first_success.get("final_url") or urls[0]),
            "title": f"批量读取 {len(selected_urls)} 个页面",
            "content": "\n\n".join(combined_parts),
            "truncated": any(page["truncated"] for page in pages),
            "content_type": "text/html",
            "renderer": "batch",
            "metadata": {
                "batch": True,
                "page_count": len(selected_urls),
                "success_count": len(successful),
                "pages": pages,
            },
            "pages": pages,
            "assets": all_assets,
            "verified_asset_urls": verified_assets,
            "artifact": None,
            "error": "" if successful else "；".join(errors[:5]),
            "research": research.budget_context(),
        }

    def _run_queued_fetch(
        self,
        arguments: Mapping[str, Any],
        research: WebResearchState,
        *,
        media_intent: bool,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        url = str(arguments.get("url") or "")
        fetch_attempts: list[dict[str, Any]] = []
        try:
            research.wait_for_fetch_slot(url)
            with fetch_deadline_context(
                research.deadline_monotonic,
                max_fetch_seconds=research.limits.max_fetch_seconds,
                attempt_log=fetch_attempts,
            ):
                tool_result = self.tools.execute(
                    "web_fetch",
                    arguments,
                    confirm_download=None,
                    media_intent=media_intent,
                )
            content = dict(tool_result.content)
        except Exception as error:
            content = {
                "ok": False,
                "url": url,
                "error": f"{type(error).__name__}: {error}",
            }
            tool_result = None
        if fetch_attempts:
            content["fetch_diagnostics"] = [
                dict(item) for item in fetch_attempts
            ]
        return {
            "content": content,
            "tool_result": tool_result,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    def _execute_inspect_image(
        self,
        arguments: Mapping[str, Any],
        research: WebResearchState,
        emit: Callable[..., None],
        continue_reason: str,
        *,
        user_text: str,
        image_intent: bool,
    ) -> dict[str, Any]:
        raw_url = arguments.get("url")
        raw_question = arguments.get("question", "")
        raw_urls = arguments.get("urls")
        if raw_url is not None and not isinstance(raw_url, str):
            reason = "inspect_image.url 必须是字符串"
            return self._blocked_inspect_image_result(
                "",
                reason,
                "invalid_image_url",
                research,
                emit,
                continue_reason,
            )
        raw_url_text = raw_url.strip() if isinstance(raw_url, str) else ""
        if raw_urls is not None and not isinstance(raw_urls, list):
            reason = "inspect_image.urls 必须是字符串数组"
            return self._blocked_inspect_image_result(
                raw_url_text,
                reason,
                "invalid_image_urls",
                research,
                emit,
                continue_reason,
            )
        url_list = (
            [
                item.strip()
                for item in raw_urls
                if isinstance(item, str) and item.strip()
            ]
            if isinstance(raw_urls, list)
            else []
        )
        if not raw_url_text and not url_list:
            reason = (
                "inspect_image 需要提供 url 或至少一个非空字符串的 urls"
            )
            return self._blocked_inspect_image_result(
                "",
                reason,
                "invalid_image_url",
                research,
                emit,
                continue_reason,
            )
        primary_url = raw_url_text or url_list[0]
        if raw_question is None:
            raw_question = ""
        if not isinstance(raw_question, str):
            reason = "inspect_image.question 必须是字符串"
            return self._blocked_inspect_image_result(
                primary_url,
                reason,
                "invalid_question",
                research,
                emit,
                continue_reason,
            )
        question = raw_question.strip() or user_text.strip()
        raw_targets: list[str] = []
        if raw_url_text:
            raw_targets.append(raw_url_text)
        raw_targets.extend(url_list)
        target_urls: list[str] = []
        normalized_targets: list[str] = []
        seen: set[str] = set()
        for candidate in raw_targets:
            norm = normalize_research_url(candidate)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            target_urls.append(candidate)
            normalized_targets.append(norm)
        if not target_urls:
            return self._blocked_inspect_image_result(
                raw_url.strip(),
                "图片 URL 必须是合法的 http/https 地址",
                "invalid_image_url",
                research,
                emit,
                continue_reason,
            )
        url = target_urls[0]
        if research.time_exceeded():
            research.set_stop_reason("time_limit")
            return self._blocked_inspect_image_result(
                url,
                "已达到本轮检索时间安全上限，停止继续调用工具",
                "time_limit",
                research,
                emit,
                continue_reason,
            )
        if research.remaining_seconds() <= max(
            0.0,
            float(self.limits.min_research_tool_seconds),
        ):
            research.set_stop_reason("time_limit")
            return self._blocked_inspect_image_result(
                url,
                "剩余时间不足以为图片读取预留安全边际，请基于已有结果收尾",
                "time_limit",
                research,
                emit,
                continue_reason,
            )
        if research.stop_reason:
            return self._blocked_inspect_image_result(
                url,
                "检索已停止："
                + stop_reason_message(research.stop_reason),
                research.stop_reason,
                research,
                emit,
                continue_reason,
            )
        limit_reason = research.image_inspection_limit_reason(url)
        if limit_reason == "max_image_inspections":
            return self._blocked_inspect_image_result(
                url,
                "每题只允许调用 1 次 inspect_image",
                limit_reason,
                research,
                emit,
                continue_reason,
            )

        valid_urls: list[str] = []
        valid_normalized: list[str] = []
        seen_valid_normalized: set[str] = set()
        any_ranking_image_ready = False
        last_reject: tuple[str, str] | None = None
        for candidate, norm in zip(target_urls, normalized_targets):
            matched_norm = (
                norm if norm in research.image_candidate_urls else ""
            )
            if not matched_norm:
                for candidate_norm in research.image_candidate_urls:
                    variants = {
                        normalize_research_url(variant)
                        for variant in image_url_variants(candidate_norm)
                    }
                    if norm in variants:
                        matched_norm = candidate_norm
                        break
            validation_norm = matched_norm or norm
            if research.image_already_inspected(validation_norm):
                continue
            candidate_ok = bool(matched_norm)
            image_search_candidate = (
                image_intent and norm in research.known_url_sources
            )
            ranking_image_ready = research.ranking_post_image_ready(
                validation_norm
            )
            if (
                research.image_period_mismatch(validation_norm)
                and validation_norm not in research.user_urls
            ):
                last_reject = (
                    "该配图来自非目标月份榜单帖，不能作为本题视觉证据",
                    "period_mismatch",
                )
                continue
            if (
                research.image_is_decorative(validation_norm)
                and not image_search_candidate
            ):
                last_reject = (
                    "该图片是页面头像/图标等装饰候选，不作为本题视觉证据",
                    "decorative_image",
                )
                continue
            if not candidate_ok and not image_search_candidate and not ranking_image_ready:
                last_reject = (
                    "只能读取用户消息或本轮搜索/抓取结果中与本问题相关的图片",
                    "image_not_relevant",
                )
                continue
            if validation_norm in seen_valid_normalized:
                continue
            seen_valid_normalized.add(validation_norm)
            # Prefer the canonical discovered URL so the image inspector can
            # try its own high-resolution variants first and fall back safely.
            valid_urls.append(validation_norm if matched_norm else candidate)
            valid_normalized.append(validation_norm)
            any_ranking_image_ready = (
                any_ranking_image_ready or ranking_image_ready
            )

        if not valid_urls:
            reject_message, reject_code = last_reject or (
                "只能读取用户消息或本轮搜索/抓取结果中与本问题相关的图片",
                "image_not_relevant",
            )
            return self._blocked_inspect_image_result(
                url,
                reject_message,
                reject_code,
                research,
                emit,
                continue_reason,
            )
        if (
            not image_intent
            and research.valid_content_count > 0
            and not raw_question.strip()
            and not any_ranking_image_ready
        ):
            return self._blocked_inspect_image_result(
                url,
                "网页正文已可回答，且未说明正文缺少的关键字段，"
                "不追加视觉调用",
                "body_available",
                research,
                emit,
                continue_reason,
            )
        if self.limits.reserve_final_model_call:
            remaining_calls = (
                self.limits.max_tool_rounds
                - research.total_model_calls()
            )
            if remaining_calls < 2:
                return self._blocked_inspect_image_result(
                    url,
                    "模型请求预算不足以同时保留视觉读取和最终回答，"
                    "不追加视觉调用",
                    "image_model_budget",
                    research,
                    emit,
                    continue_reason,
                )

        research.register_image_inspection_attempt_many(valid_normalized)
        origin = research.image_candidate_origin(valid_normalized[0])
        origin_evidence = origin.get("evidence_source")
        referer = str(origin.get("source_url") or "").strip()
        started = time.perf_counter()
        result = inspect_image_evidence(
            url=valid_urls[0],
            urls=valid_urls,
            question=question,
            vision_client=self.llm_client,
            request_mode=DEFAULT_VISION_REQUEST_MODE,
            on_model_call=research.register_vision_model_call,
            referer=referer,
            source_evidence=(
                origin_evidence
                if isinstance(origin_evidence, Mapping)
                else None
            ),
            request_timeout=max(
                0.5,
                min(
                    _MAIN_MODEL_TIMEOUT_SECONDS,
                    research.remaining_seconds() - 0.5,
                ),
            ),
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        ok = result.get("ok") is True
        answer = str(result.get("answer") or "")
        confidence = float(result.get("confidence") or 0.0)
        error = str(result.get("error") or "")
        image_audit = web_auth_audit(str(result.get("final_url") or url))
        result_metadata = result.get("metadata")
        result_evidence = (
            result_metadata.get("evidence_source")
            if isinstance(result_metadata, Mapping)
            else None
        )
        if isinstance(result_evidence, Mapping):
            evidence_source = normalize_evidence_source(
                result_evidence,
                fallback_url=str(result.get("final_url") or url),
                fallback_transport="static",
                fallback_access_mode=image_audit["access_mode"],
                fallback_auth_profile=image_audit["auth_profile"],
            )
        elif isinstance(origin_evidence, Mapping):
            evidence_source = normalize_evidence_source(
                origin_evidence,
                fallback_url=str(result.get("final_url") or url),
                fallback_transport="static",
                fallback_access_mode=str(
                    origin_evidence.get("access_mode") or "anonymous"
                ),
                fallback_auth_profile=str(
                    origin_evidence.get("auth_profile") or ""
                ),
            )
        else:
            evidence_source = classify_evidence_source(
                str(result.get("final_url") or url),
                content_type=str(result.get("content_type") or ""),
                transport="static",
                access_mode=image_audit["access_mode"],
                auth_profile=image_audit["auth_profile"],
            )
        metadata_out = result.get("metadata")
        if not isinstance(metadata_out, dict):
            metadata_out = {}
            result["metadata"] = metadata_out
        metadata_out["evidence_source"] = dict(evidence_source)
        research.observe_image_inspection(
            ok=ok,
            url=url,
        )
        if ok:
            research.update_no_new_evidence(True)
        step = research.append_step(
            {
                "type": "inspect_image",
                "url": url,
                "final_url": str(result.get("final_url") or url),
                "question": question[:300],
                "outcome": "success" if ok else "error",
                "ok": ok,
                "evidence_type": "visual",
                "confidence": confidence,
                "answer_chars": len(answer),
                "error": error,
                "request_mode": str(
                    result.get("request_mode")
                    or DEFAULT_VISION_REQUEST_MODE
                ),
                "evidence_source": evidence_source,
                "source_class": evidence_source["class"],
                "source_tier": evidence_source["tier"],
                "source_label": evidence_source["label"],
                "transport": evidence_source["transport"],
                "access_mode": evidence_source["access_mode"],
                "auth_profile": evidence_source["auth_profile"],
                "period_match": origin.get("period_match"),
                "elapsed_ms": elapsed_ms,
                "reason": continue_reason,
            }
        )
        if ok:
            message = f"已读取图片视觉证据（置信度 {confidence:.2f}）"
        else:
            message = f"读取图片视觉证据失败：{error}"
        emit(EventKind.STATUS, message, {"web_research": step})
        result["research"] = research.budget_context()
        return result

    def _blocked_inspect_image_result(
        self,
        url: str,
        reason: str,
        code: str,
        research: WebResearchState,
        emit: Callable[..., None],
        continue_reason: str,
    ) -> dict[str, Any]:
        normalized = normalize_research_url(url) or url
        origin = research.image_candidate_origin(normalized)
        origin_evidence = origin.get("evidence_source")
        audit = web_auth_audit(url)
        if isinstance(origin_evidence, Mapping):
            evidence_source = normalize_evidence_source(
                origin_evidence,
                fallback_url=url,
                fallback_transport="static",
                fallback_access_mode=str(
                    origin_evidence.get("access_mode") or "anonymous"
                ),
                fallback_auth_profile=str(
                    origin_evidence.get("auth_profile") or ""
                ),
            )
        else:
            evidence_source = classify_evidence_source(
                url,
                transport="static",
                access_mode=audit["access_mode"],
                auth_profile=audit["auth_profile"],
            )
        step = research.append_step(
            {
                "type": "inspect_image",
                "url": url,
                "blocked": code,
                "evidence_type": "visual",
                "confidence": 0.0,
                "message": reason,
                "reason": continue_reason,
                "evidence_source": evidence_source,
                "source_class": evidence_source["class"],
                "source_tier": evidence_source["tier"],
                "source_label": evidence_source["label"],
                "transport": evidence_source["transport"],
                "access_mode": evidence_source["access_mode"],
                "auth_profile": evidence_source["auth_profile"],
                "elapsed_ms": 0,
            }
        )
        emit(
            EventKind.STATUS,
            f"已跳过图片读取：{reason}",
            {"web_research": step},
        )
        return {
            "ok": False,
            "image_url": url,
            "answer": "",
            "evidence_type": "visual",
            "confidence": 0.0,
            "error": reason,
            "blocked": code,
            "metadata": {"evidence_source": evidence_source},
            "evidence_source": evidence_source,
            "research": research.budget_context(),
        }

    def _blocked_web_call(
        self,
        name: str,
        arguments: Mapping[str, Any],
        research: WebResearchState,
        *,
        new_searches_in_round: int = 0,
        allow_undiscovered_single: bool = True,
    ) -> tuple[str, str, dict[str, Any]]:
        # Web research state must never block music or download tools.
        if name not in _WEB_TOOL_NAMES:
            return "", "", {}
        if research.time_exceeded():
            research.set_stop_reason("time_limit")
            return (
                "已达到本轮检索时间安全上限，停止继续调用工具",
                "time_limit",
                {},
            )
        min_tool_seconds = max(
            0.0,
            float(self.limits.min_research_tool_seconds),
        )
        if research.remaining_seconds() <= min_tool_seconds:
            research.set_stop_reason("time_limit")
            return (
                "剩余时间不足以为新的工具调用预留安全边际，"
                "请基于已有结果收尾",
                "time_limit",
                {},
            )
        if research.stop_reason:
            return (
                "检索已停止："
                f"{stop_reason_message(research.stop_reason)}",
                research.stop_reason,
                {},
            )
        if name == "web_search":
            query = arguments.get("query")
            if isinstance(query, str) and research.is_duplicate_query(query):
                return (
                    "已有结果，未重复搜索相同或语义重复查询："
                    f"{' '.join(query.split())}",
                    "duplicate_query",
                    {},
                )
            image_reservation = research.ranking_image_reservation_reason()
            if image_reservation:
                return image_reservation, "reserve_image", {}
            if isinstance(query, str):
                reservation = research.search_reservation_reason(
                    query,
                    tool_rounds_remaining=research.tool_rounds_remaining,
                )
                if reservation:
                    return reservation, "reserve_fetch", {}
            limit_reason = research.search_limit_reason()
            if limit_reason:
                return (
                    "已达到本轮搜索调用安全上限，请使用已有结果；"
                    "可继续 web_fetch 读取已有候选 URL 或读取图片，"
                    "不要重复请求搜索",
                    limit_reason,
                    {},
                )
            per_round_limit = research.limits.max_web_searches_per_round
            if (
                per_round_limit is not None
                and new_searches_in_round >= max(1, per_round_limit)
            ):
                return (
                    "本轮已有结果；每轮最多新增 "
                    f"{max(1, per_round_limit)} 个 web_search，"
                    "后续搜索已跳过且未消耗额度",
                    "round_search_limit",
                    {},
                )
            if isinstance(query, str):
                research.register_search(query)
        elif name == "web_fetch":
            raw_url = arguments.get("url")
            details: dict[str, Any] = {}
            if isinstance(raw_url, str) and research.is_duplicate_url(
                raw_url
            ):
                cached_outcome = research.record_cache_hit(raw_url)
                return (
                    "同一 URL 已尝试抓取，未重复请求："
                    f"{normalize_research_url(raw_url) or raw_url.strip()}",
                    "duplicate_url",
                    {"cached_outcome": cached_outcome},
                )
            if isinstance(raw_url, str):
                circuit_reason = research.host_circuit_reason(raw_url)
                if circuit_reason:
                    return circuit_reason, "host_circuit_open", {}
            if isinstance(raw_url, str):
                candidate_reason, provenance = (
                    research.fetch_candidate_reason(
                        raw_url,
                        allow_undiscovered_single=(
                            allow_undiscovered_single
                        ),
                    )
                )
                if candidate_reason:
                    return candidate_reason, provenance, details
                details["provenance"] = provenance
            limit_reason = research.fetch_limit_reason()
            if limit_reason:
                research.set_stop_reason(limit_reason)
                return (
                    "已达到本轮抓取调用安全上限，请使用已有结果",
                    limit_reason,
                    {},
                )
            if isinstance(raw_url, str):
                reservation = research.fetch_reservation_reason(raw_url)
                if reservation:
                    return reservation, "reserve_fetch", {}
            if isinstance(raw_url, str):
                research.register_fetch(raw_url)
            return "", "", details
        return "", "", {}

    def _record_blocked_web_step(
        self,
        research: WebResearchState,
        emit: Callable[..., None],
        name: str,
        arguments: Mapping[str, Any],
        reason: str,
        code: str,
        continue_reason: str,
        *,
        cache_summary: Mapping[str, Any] | None = None,
    ) -> None:
        if name == "web_search":
            step = research.append_step(
                {
                    "type": "web_search",
                    "query": str(arguments.get("query") or ""),
                    "blocked": code,
                    "reason": continue_reason,
                    "message": reason,
                    "elapsed_ms": 0,
                }
            )
            message = f"已跳过搜索：{reason}"
        else:
            extra: dict[str, Any] = {}
            if code in {
                "goal_mismatch",
                "undiscovered_url",
                "invalid_url",
            }:
                extra["queue_blocked"] = True
            if code == "duplicate_url":
                if isinstance(cache_summary, Mapping):
                    extra["cache_hit"] = True
                    extra["cached_outcome"] = dict(cache_summary)
                else:
                    extra["duplicate_in_round"] = True
            step = research.append_step(
                {
                    "type": "web_fetch",
                    "url": str(arguments.get("url") or ""),
                    "blocked": code,
                    "reason": continue_reason,
                    "message": reason,
                    "elapsed_ms": 0,
                    **extra,
                }
            )
            message = f"已跳过抓取：{reason}"
        emit(EventKind.STATUS, message, {"web_research": step})

    def _record_search_step(
        self,
        research: WebResearchState,
        emit: Callable[..., None],
        content: Mapping[str, Any],
        requested_query: str,
        elapsed_ms: int,
        continue_reason: str,
    ) -> None:
        query = str(content.get("query") or requested_query)
        ok = content.get("ok") is True
        results = (
            content.get("results")
            if ok
            and isinstance(content.get("results"), list)
            else []
        )
        navigation_kind = detect_navigation(query)
        search_outcome = research.observe_search_outcome(
            ok=ok,
            result_count=len(results),
            navigation_kind=navigation_kind,
        )
        new_urls, source_changed = research.observe_search_results(
            results,
            query=query,
        )
        new_evidence = bool(new_urls or source_changed)
        streak = research.update_no_new_evidence(
            new_evidence,
            navigation_kind=navigation_kind,
        )
        if streak >= 2:
            research.set_stop_reason("no_new_evidence")

        provider_status = content.get("provider_status")
        if not isinstance(provider_status, dict):
            provider_status = {}
        returned_counts = {
            name: status.get("count", 0)
            for name, status in provider_status.items()
            if isinstance(status, dict)
        }
        result_urls: list[str] = []
        for item in results:
            if not isinstance(item, Mapping):
                continue
            raw_url = str(item.get("url") or "")
            normalized = normalize_research_url(raw_url)
            if normalized and normalized not in result_urls:
                result_urls.append(normalized)
            if looks_like_image_url(raw_url):
                research.observe_image_candidate(
                    raw_url,
                    "search",
                    origin={
                        "source_url": "",
                        "evidence_source": search_snippet_evidence(),
                        "period_match": None,
                    },
                )
        candidates = [
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "source": str(item.get("source") or ""),
                "sources": list(item.get("sources") or []),
                "published": str(item.get("published") or ""),
                "evidence_source": normalize_evidence_source(
                    item.get("evidence_source"),
                    fallback_url=str(item.get("url") or ""),
                    fallback_transport="search",
                )
                if item.get("evidence_source")
                else search_snippet_evidence(),
            }
            for item in results[:_MAX_TRACE_CANDIDATES]
            if isinstance(item, Mapping)
        ]
        step = research.append_step(
            {
                "type": "web_search",
                "query": query,
                "outcome": search_outcome,
                "navigation_kind": navigation_kind,
                "provider_status": provider_status,
                "returned_counts": returned_counts,
                "deduped_count": int(content.get("count") or len(results)),
                "result_urls": result_urls,
                "new_unique_urls": len(new_urls),
                "new_evidence": new_evidence,
                "no_new_evidence_streak": streak,
                "elapsed_ms": elapsed_ms,
                "reason": continue_reason,
                "evidence_source": search_snippet_evidence(),
                "diagnostics": {
                    "requested_query": query,
                    "provider_status": provider_status,
                    "candidates": candidates,
                    "error": str(content.get("error") or ""),
                },
            }
        )
        message = (
            _web_search_status_message(content)
            if content.get("ok") is True
            else f"web_search 失败：{content.get('error') or '未返回结果'}"
        )
        emit(EventKind.STATUS, message, {"web_research": step})

    def _record_fetch_step(
        self,
        research: WebResearchState,
        emit: Callable[..., None],
        content: Mapping[str, Any],
        requested_url: str,
        elapsed_ms: int,
        continue_reason: str,
        *,
        task: ResearchFetchTask | None = None,
    ) -> None:
        ok = content.get("ok") is True
        body = str(content.get("content") or "")
        error = str(content.get("error") or "")
        final_url = str(content.get("final_url") or content.get("url") or "")
        title = str(content.get("title") or "")
        metadata = content.get("metadata")
        evidence_audit = web_auth_audit(final_url or requested_url)
        renderer = str(content.get("renderer") or "static")
        evidence_source = normalize_evidence_source(
            (
                metadata.get("evidence_source")
                if isinstance(metadata, Mapping)
                else None
            ),
            fallback_url=final_url or requested_url,
            fallback_transport=renderer,
            fallback_access_mode=evidence_audit["access_mode"],
            fallback_auth_profile=evidence_audit["auth_profile"],
            title=title,
            content_type=str(content.get("content_type") or ""),
        )
        research.observe_url_evidence_source(
            requested_url,
            evidence_source,
        )
        if final_url:
            research.observe_url_evidence_source(
                final_url,
                evidence_source,
            )
        navigation_kind = (
            detect_navigation(requested_url)
            or detect_navigation(final_url)
        )
        raw_assets = content.get("assets")
        assets = (
            [
                item
                for item in raw_assets
                if isinstance(item, Mapping)
                and str(item.get("url") or "").strip()
            ]
            if isinstance(raw_assets, list)
            else []
        )
        raw_links = content.get("links")
        if not isinstance(raw_links, list):
            raw_metadata_for_links = content.get("metadata")
            if isinstance(raw_metadata_for_links, Mapping):
                raw_links = raw_metadata_for_links.get("page_links")
        page_link_candidates = (
            [
                {
                    "url": str(item.get("url") or "").strip(),
                    "text": str(item.get("text") or "").strip(),
                    "rel": str(item.get("rel") or "").strip(),
                }
                for item in raw_links
                if isinstance(item, Mapping)
                and str(item.get("url") or "").strip()
            ]
            if isinstance(raw_links, list)
            else []
        )
        valid_content, new_evidence, outcome = research.observe_fetch_result(
            body,
            ok=ok,
            error=error,
            artifact_valid=bool(content.get("verified_asset_urls")),
            navigation_kind=navigation_kind,
        )
        target_date_present = research.observe_target_date(
            body,
            readable=ok and bool(body.strip()),
            title=title,
        )
        social_post = research.observe_social_post_fetch(
            requested_url=requested_url,
            final_url=final_url,
            content=body,
            ok=ok,
        )
        if social_post and research.ranking_list_goal:
            target_date_present = (
                research.observe_ranking_post_period_from_content(
                    social_post,
                    title=title,
                    content=body,
                    readable=ok and bool(body.strip()),
                    fallback=target_date_present,
                )
            )
        period_matches = target_date_present is not False
        asset_urls: list[str] = []
        verified_asset_urls: list[str] = []
        for asset in assets:
            url = str(asset.get("url") or "").strip()
            if url and url not in asset_urls:
                asset_urls.append(url)
            if (
                asset.get("verified") is True
                and url
                and url not in verified_asset_urls
            ):
                verified_asset_urls.append(url)
            media_type = str(asset.get("media_type") or "").casefold()
            if (
                media_type in SUPPORTED_IMAGE_CONTENT_TYPES
                or looks_like_image_url(url)
            ):
                research.observe_image_candidate(
                    url,
                    "fetch_asset",
                    title=str(asset.get("title") or ""),
                    decorative=bool(asset.get("decorative")),
                    origin={
                        "source_url": final_url or requested_url,
                        "evidence_source": evidence_source,
                        "period_match": target_date_present,
                    },
                )
                if social_post:
                    research.observe_ranking_post_image(
                        url,
                        social_post,
                        decorative=research.image_is_decorative(url),
                        period_match=period_matches,
                        source_evidence=evidence_source,
                    )
        artifact = content.get("artifact")
        content_type = str(content.get("content_type") or "").casefold()
        if content_type in SUPPORTED_IMAGE_CONTENT_TYPES:
            image_origin = {
                "source_url": final_url or requested_url,
                "evidence_source": evidence_source,
                "period_match": target_date_present,
            }
            research.observe_image_candidate(
                requested_url,
                "fetch_image",
                origin=image_origin,
            )
            research.observe_image_candidate(
                final_url,
                "fetch_image",
                origin=image_origin,
            )
            if isinstance(artifact, Mapping):
                research.observe_image_candidate(
                    str(artifact.get("url") or ""),
                    "fetch_image",
                    origin=image_origin,
                )
        if outcome in {"success", "media"}:
            research.mark_fetch_succeeded(requested_url)
            if content.get("final_url"):
                research.mark_fetch_succeeded(final_url)
        observed_links: tuple[dict[str, str], ...] = ()
        if ok and body.strip() and outcome not in {"error", "timeout", "empty"}:
            observed_links = research.observe_page_links(
                page_link_candidates,
                source_url=final_url or requested_url,
                source_relevant=True,
            )
        navigation_links = [
            dict(item)
            for item in observed_links
            if item.get("navigation_kind")
        ][:20]
        streak = research.update_no_new_evidence(
            new_evidence,
            navigation_kind=navigation_kind,
            countable=outcome in {"empty", "insufficient_body"},
        )
        if streak >= 2:
            research.set_stop_reason("no_new_evidence")

        renderer_error = (
            str(metadata.get("renderer_error") or "")
            if isinstance(metadata, Mapping)
            else ""
        )
        firecrawl_fallback = (
            str(metadata.get("firecrawl_fallback") or "")
            if isinstance(metadata, Mapping)
            else ""
        )
        primary_renderer = (
            str(metadata.get("primary_renderer") or "")
            if isinstance(metadata, Mapping)
            else ""
        )
        primary_error = (
            str(metadata.get("primary_error") or "")
            if isinstance(metadata, Mapping)
            else ""
        )
        content_chars = len(body.strip())
        evidence_summary = {
            "content_status": outcome,
            "content_chars": content_chars,
            "content_type": str(content.get("content_type") or ""),
            "target_date_present": target_date_present,
            "source_class": evidence_source["class"],
            "source_tier": evidence_source["tier"],
            "access_mode": evidence_source["access_mode"],
            "image_candidate_count": len(asset_urls),
            "verified_media_count": len(verified_asset_urls),
            "navigation_link_count": len(navigation_links),
        }
        cache_summary = research.cache_fetch_outcome(
            requested_url,
            outcome=outcome,
            final_url=final_url,
            renderer=renderer,
            content_chars=content_chars,
            error=error,
            evidence_source=evidence_source,
        )
        failure_kind = ""
        raw_fetch_diagnostics = content.get("fetch_diagnostics")
        fetch_attempts = (
            [
                dict(item)
                for item in raw_fetch_diagnostics
                if isinstance(item, Mapping)
            ]
            if isinstance(raw_fetch_diagnostics, list)
            else []
        )
        if not ok:
            last_kind = (
                str(fetch_attempts[-1].get("failure_kind") or "")
                if fetch_attempts
                else ""
            )
            lowered = error.casefold()
            if last_kind:
                failure_kind = last_kind
            elif "登录" in error or "访问权限" in error:
                failure_kind = "access_boundary"
            elif "timeout" in lowered or "超时" in error:
                failure_kind = "timeout"
            elif (
                "connection" in lowered
                or "reset by peer" in lowered
                or "网络请求失败" in error
            ):
                failure_kind = "connection"
            elif re.search(r"\bHTTP(?:\s+Error)?\s+5\d\d\b", error):
                failure_kind = "http_5xx"
            elif re.search(r"\bHTTP(?:\s+Error)?\s+4\d\d\b", error):
                failure_kind = "http_4xx"
            else:
                failure_kind = outcome
        research.observe_host_fetch_result(
            requested_url,
            ok=ok,
            failure_kind=failure_kind,
        )
        if task is not None:
            task.status = outcome
            task.content_status = outcome
            task.final_url = final_url
            task.renderer = renderer
            task.content_chars = content_chars
            task.evidence_summary = dict(evidence_summary)
            task.image_candidates = list(asset_urls[:20])
            task.navigation_links = list(navigation_links)
            task.failure_reason = (
                error[:300] if error else ("" if ok else outcome)
            )
            task.source_class = str(evidence_source["class"])
            task.source_tier = int(evidence_source["tier"])
            task.source_label = str(evidence_source["label"])
            task.transport = str(evidence_source["transport"])
            task.access_mode = str(evidence_source["access_mode"])
            task.auth_profile = str(evidence_source["auth_profile"])
        step = research.append_step(
            {
                "type": "web_fetch",
                "url": requested_url,
                "final_url": final_url,
                "title": title,
                "outcome": outcome,
                "navigation_kind": navigation_kind,
                "valid_content": valid_content,
                "content_chars": content_chars,
                "target_date_present": target_date_present,
                "period_mismatch": bool(
                    research.ranking_list_goal
                    and target_date_present is False
                ),
                "truncated": bool(content.get("truncated")),
                "renderer": renderer,
                "evidence_source": evidence_source,
                "source_class": evidence_source["class"],
                "source_tier": evidence_source["tier"],
                "source_label": evidence_source["label"],
                "transport": evidence_source["transport"],
                "access_mode": evidence_source["access_mode"],
                "auth_profile": evidence_source["auth_profile"],
                "renderer_error": renderer_error,
                "primary_renderer": primary_renderer,
                "firecrawl_fallback": firecrawl_fallback,
                "primary_error": primary_error,
                "media_candidate_count": len(asset_urls),
                "verified_media_count": len(verified_asset_urls),
                "asset_urls": asset_urls,
                "image_candidates": list(asset_urls[:20]),
                "verified_asset_urls": verified_asset_urls,
                "page_links": [
                    dict(item) for item in observed_links[:100]
                ],
                "navigation_links": navigation_links,
                "evidence_summary": evidence_summary,
                "content_status": outcome,
                "failure_kind": failure_kind,
                "failure_reason": error[:300],
                "cache_summary": cache_summary,
                "new_evidence": new_evidence,
                "no_new_evidence_streak": streak,
                "elapsed_ms": elapsed_ms,
                "reason": continue_reason,
                "queue_task": task.to_trace() if task is not None else None,
                "diagnostics": {
                    "requested_url": requested_url,
                    "final_url": final_url,
                    "error": error,
                    "renderer_error": renderer_error,
                    "primary_renderer": primary_renderer,
                    "firecrawl_fallback": firecrawl_fallback,
                    "primary_error": primary_error,
                    "fetch_attempts": fetch_attempts,
                    "structured_data_summary": (
                        metadata.get("structured_data_summary")
                        if isinstance(metadata, Mapping)
                        else None
                    ),
                },
            }
        )
        if outcome == "media":
            message = "已验证网页媒体资源"
        elif not ok:
            label = "超时" if outcome == "timeout" else "失败"
            message = f"读取网页{label}：{requested_url}"
        elif outcome == "empty":
            message = "已读取页面，但正文为空"
        elif outcome == "insufficient_body":
            suffix = f"：{title}" if title else ""
            message = f"已读取页面但正文不足{suffix}"
        else:
            message = f"已读取网页正文：{title}" if title else "已读取网页正文"
        emit(EventKind.STATUS, message, {"web_research": step})

    @staticmethod
    def _continue_reason(
        model_content: str,
        research: WebResearchState,
    ) -> str:
        cleaned = " ".join(model_content.split())
        if cleaned:
            return cleaned[:160]
        if research.search_calls == 0:
            return "需要搜索候选来源以核验"
        if research.fetch_calls == 0 and research.valid_content_count == 0:
            return "搜索摘要不足以确认，继续读取原始页面"
        return "现有结果不足以核验，继续检索"

    def _model_finished_message(self, research: WebResearchState) -> str:
        if research.valid_content_count and research.visual_evidence_count:
            return (
                f"已获得 {research.valid_content_count} 篇有效正文和"
                f" {research.visual_evidence_count} 张图片视觉证据，"
                "模型结束检索并整理回答"
            )
        if research.valid_content_count:
            return (
                f"已获得 {research.valid_content_count} 篇有效正文，"
                "模型结束检索并整理回答"
            )
        if research.visual_evidence_count:
            return (
                f"已获得 {research.visual_evidence_count} 张图片视觉证据，"
                "模型结束检索并整理回答"
            )
        return "未获得有效正文，模型结束检索并基于有限证据回答"

    def _finalize_turn(
        self,
        research: WebResearchState,
        tool_outcomes: list[tuple[str, dict[str, Any]]],
        emit: Callable[..., None],
        *,
        user_text: str,
        reason: str,
        try_model: bool,
        note: str = "",
    ) -> tuple[str, tuple[str, ...]]:
        message = self._stop_message(reason, research)
        stop_step = research.finish_step(reason, message)
        emit(
            EventKind.STATUS,
            f"检索停止：{message}"
            f"（搜索 {research.search_calls} 次，"
            f"抓取 {research.fetch_calls} 次，"
            f"有效正文 {research.valid_content_count} 篇）",
            {"web_research": stop_step},
        )
        if note and not try_model:
            emit(
                EventKind.STATUS,
                f"最终整理模型不可用：{note}",
            )

        fallback = self._build_research_fallback(
            research,
            tool_outcomes,
            reason,
        )
        final_text = fallback
        finalization_timeout: float | None = None
        if try_model and self.llm_client is not None:
            finalization_timeout = self._finalization_model_timeout(research)
            if finalization_timeout is None:
                emit(
                    EventKind.STATUS,
                    "距离总时限剩余时间不足，跳过最终整理模型调用，"
                    "使用已获得证据生成有限回答。",
                )
        if (
            try_model
            and self.llm_client is not None
            and finalization_timeout is not None
        ):
            instruction = self._finalization_instruction(reason, message)
            self.messages.append({"role": "user", "content": instruction})
            try:
                completion = self._complete_with_recovery(
                    [],
                    emit,
                    timeout=finalization_timeout,
                    deadline_monotonic=research.hard_deadline_monotonic,
                )
                model_text = completion.content.strip()
                if completion.tool_calls or not model_text:
                    final_text = fallback
                else:
                    final_text = (
                        model_text
                        + "\n\n"
                        + self._evidence_boundary_note(research, tool_outcomes)
                    )
            except (
                AllModelsFailedError,
                LLMNoModelsError,
                LLMClientError,
            ) as error:
                if self._is_rate_limit_error(error):
                    emit(
                        EventKind.STATUS,
                        "最终整理达到平台模型调用上限，"
                        "使用已有工具结果收尾。",
                        {"rate_limited": True},
                    )
                else:
                    emit(
                        EventKind.OFFLINE_FALLBACK,
                        "最终整理模型不可用，已使用已有检索结果摘要："
                        f"{error}",
                    )
                final_text = fallback
            finally:
                if (
                    self.messages
                    and self.messages[-1].get("role") == "user"
                    and self.messages[-1].get("content") == instruction
                ):
                    self.messages.pop()

        final_text = self._apply_answer_strategy(
            user_text,
            final_text,
            tool_outcomes,
            research,
            emit,
        )
        final_text, grounding_violations = self._apply_grounding(
            user_text,
            final_text,
            research,
            emit,
        )
        final_text = self._append_visual_diagnostic_note(
            final_text,
            tool_outcomes,
        )
        final_text = self._append_evidence_inventory(
            final_text,
            tool_outcomes,
        )
        self.messages.append({"role": "assistant", "content": final_text})
        self._trim_history()
        emit(EventKind.ASSISTANT_MESSAGE, final_text)
        return final_text, grounding_violations

    def _apply_grounding(
        self,
        user_text: str,
        final_text: str,
        research: WebResearchState,
        emit: Callable[..., None],
    ) -> tuple[str, tuple[str, ...]]:
        trace = research.trace()
        final_text = self._ensure_source_links(final_text, trace)
        violations = check_grounded(
            final_text,
            trace,
            user_text,
            previous_urls=self.session_tool_urls,
        )
        if not violations:
            return final_text, ()

        emit(
            EventKind.STATUS,
            "证据校验发现问题，正在执行一次答案修正。",
            {"grounding_violations": list(violations)},
        )
        instruction = (
            "[系统证据校验]\n"
            "待修正回答：\n"
            f"{final_text}\n\n"
            "当前回答存在以下引用或证据表述问题：\n"
            + "\n".join(f"- {item}" for item in violations)
            + "\n硬约束：\n"
            "1. 只修改引用 URL 与证据表述；必须保留候选答案，已写出的"
            "候选数值/名称必须原样保留，不得删除。\n"
            "2. 若 URL ungrounded，必须用工具结果中出现过的等价 URL 替换，"
            "而不是删除候选答案。\n"
            "3. 引用只能使用本轮工具结果、用户消息自带 URL 或当前会话之前"
            "轮次已经获得的工具 URL。\n"
            "只输出修正后的最终回答，不要调用任何工具。"
        )
        grounding_timeout = self._grounding_model_timeout(research)
        if grounding_timeout is None:
            emit(
                EventKind.STATUS,
                "距离总时限剩余时间不足，跳过模型证据修正，"
                "直接使用确定性修正与证据边界。",
            )
            return self._sanitize_ungrounded_output(final_text, violations), violations
        self.messages.append({"role": "user", "content": instruction})
        try:
            if self.llm_client is None:
                raise LLMNoModelsError("没有可用模型执行证据修正")
            completion = self._complete_with_recovery(
                [],
                emit,
                timeout=grounding_timeout,
                deadline_monotonic=research.hard_deadline_monotonic,
            )
            corrected = completion.content.strip()
            if completion.tool_calls or not corrected:
                corrected = ""
        except (
            AllModelsFailedError,
            LLMNoModelsError,
            LLMClientError,
        ) as error:
            emit(
                EventKind.STATUS,
                f"证据修正模型不可用：{error}",
            )
            corrected = ""
        finally:
            if (
                self.messages
                and self.messages[-1].get("role") == "user"
                and self.messages[-1].get("content") == instruction
            ):
                self.messages.pop()

        if not corrected:
            return (
                self._sanitize_ungrounded_output(final_text, violations),
                violations,
            )
        corrected_violations = check_grounded(
            corrected,
            trace,
            user_text,
            previous_urls=self.session_tool_urls,
        )
        if corrected_violations:
            return (
                self._sanitize_ungrounded_output(
                    corrected,
                    corrected_violations,
                ),
                corrected_violations,
            )
        return corrected, ()

    @staticmethod
    def _ensure_source_links(
        final_text: str,
        trace: tuple[Mapping[str, Any], ...],
    ) -> str:
        if extract_urls(final_text):
            return final_text
        sources: dict[str, tuple[int, int, str, str]] = {}

        def add_source(
            url: str,
            evidence: Mapping[str, Any],
            priority: int,
        ) -> None:
            if not url or url in sources:
                return
            sources[url] = (
                int(evidence.get("tier") or 6),
                priority,
                str(evidence.get("label") or SOURCE_LABELS["search_snippet"]),
                url,
            )

        for step in trace:
            if step.get("type") == "inspect_image":
                if step.get("outcome") != "success":
                    continue
                url = str(
                    step.get("final_url") or step.get("url") or ""
                ).strip()
                raw_evidence = step.get("evidence_source")
                evidence = normalize_evidence_source(
                    raw_evidence,
                    fallback_url=url,
                    fallback_transport="static",
                )
                add_source(url, evidence, 0)
            elif step.get("type") == "web_fetch":
                if step.get("outcome") not in {"success", "media"}:
                    continue
                url = str(
                    step.get("final_url") or step.get("url") or ""
                ).strip()
                evidence = normalize_evidence_source(
                    step.get("evidence_source"),
                    fallback_url=url,
                    fallback_transport=str(
                        step.get("renderer") or "static"
                    ),
                )
                add_source(url, evidence, 1)
            elif step.get("type") == "web_search":
                result_urls = step.get("result_urls")
                if isinstance(result_urls, list):
                    for value in result_urls:
                        url = str(value or "").strip()
                        add_source(url, search_snippet_evidence(), 2)
        ordered = sorted(sources.values())[:5]
        if not ordered:
            return final_text
        return final_text.rstrip() + (
            "\n\n工具返回的来源：\n"
            + "\n".join(
                f"- {label}：{url}"
                for _tier, _priority, label, url in ordered
            )
        )

    @staticmethod
    def _append_note(final_text: str, note: str) -> str:
        if not final_text.strip():
            return note
        if note in final_text:
            return final_text
        return final_text.rstrip() + "\n\n" + note

    @classmethod
    def _append_visual_diagnostic_note(
        cls,
        final_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> str:
        diagnostics: list[str] = []
        for name, content in outcomes:
            if name != "inspect_image" or content.get("ok") is True:
                continue
            if content.get("blocked"):
                continue
            error = str(content.get("error") or "").strip()
            if not error:
                error = "视觉读取失败，但工具未返回具体诊断"
            if error not in final_text and error not in diagnostics:
                diagnostics.append(error)
        if not diagnostics:
            return final_text
        return cls._append_note(
            final_text,
            "图片视觉读取诊断（不等同于“未找到”）："
            + "；".join(diagnostics[:2]),
        )

    @staticmethod
    def _append_evidence_inventory(
        final_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> str:
        """Expose lower-tier sources and required disclosures when applicable."""

        entries: list[tuple[dict[str, Any], str]] = []
        seen: set[tuple[str, str]] = set()
        for name, content in outcomes:
            if name not in {"web_fetch", "inspect_image"}:
                continue
            if content.get("ok") is not True:
                continue
            url = str(
                content.get("final_url")
                or content.get("image_url")
                or content.get("url")
                or ""
            ).strip()
            if not url:
                continue
            metadata = content.get("metadata")
            raw_evidence = (
                metadata.get("evidence_source")
                if isinstance(metadata, Mapping)
                else None
            )
            audit = web_auth_audit(url)
            evidence = normalize_evidence_source(
                raw_evidence,
                fallback_url=url,
                fallback_transport=str(
                    content.get("renderer") or "static"
                ),
                fallback_access_mode=audit["access_mode"],
                fallback_auth_profile=audit["auth_profile"],
                title=str(content.get("title") or ""),
                content_type=str(content.get("content_type") or ""),
            )
            key = (str(evidence["class"]), url)
            if key in seen:
                continue
            seen.add(key)
            entries.append((evidence, url))

        if not entries:
            return final_text
        classes = {item[0]["class"] for item in entries}
        has_third_party = "third_party" in classes
        has_mirror = "public_mirror" in classes
        if not (has_third_party or has_mirror or len(classes) >= 2):
            return final_text

        missing_urls = [
            url for _evidence, url in entries if url not in final_text
        ]
        missing_third_party_note = has_third_party and not (
            "第三方标注" in final_text
            and "非官方主页直接读取" in final_text
        )
        missing_mirror_note = has_mirror and "镜像" not in final_text
        if (
            not missing_urls
            and not missing_third_party_note
            and not missing_mirror_note
        ):
            return final_text

        grouped: dict[str, dict[str, Any]] = {}
        for evidence, url in entries:
            source_class = str(evidence["class"])
            bucket = grouped.setdefault(
                source_class,
                {
                    "label": str(evidence["label"]),
                    "urls": [],
                },
            )
            if url not in bucket["urls"]:
                bucket["urls"].append(url)

        lines = ["证据来源分级："]
        ordered = sorted(
            grouped.items(),
            key=lambda item: evidence_sort_key(
                {"tier": next(
                    e["tier"] for e, _url in entries
                    if e["class"] == item[0]
                )}
            ),
        )
        for source_class, bucket in ordered:
            label = str(bucket["label"])
            if source_class == "third_party":
                label += "（第三方标注，非官方主页直接读取）"
            elif source_class == "public_mirror":
                label += "（公开镜像/备份，需核对是否与原帖一致）"
            lines.append(
                f"- {label}：" + "、".join(bucket["urls"])
            )
        return final_text.rstrip() + "\n\n" + "\n".join(lines)

    @classmethod
    def _append_grounding_warning(
        cls,
        final_text: str,
        violations: tuple[str, ...],
    ) -> str:
        # Kept for backward compatibility; internal violation codes are not
        # appended to user-facing answers any more.
        return cls._sanitize_ungrounded_output(final_text, violations)

    @classmethod
    def _sanitize_ungrounded_output(
        cls,
        final_text: str,
        violations: tuple[str, ...],
    ) -> str:
        """Remove raw ungrounded URLs/internal codes from user-facing text."""

        text = str(final_text or "")
        for violation in violations:
            marker = "ungrounded_url:"
            if not violation.startswith(marker):
                continue
            url = violation[len(marker) :].strip()
            if not url:
                continue
            escaped = re.escape(url)
            # Remove complete Markdown links containing the ungrounded URL
            # prefix first, then any bare URL token that starts with it
            # (including trailing encoded query fragments).
            text = re.sub(
                r"\[[^\]]*\]\([^)]*" + escaped + r"[^)]*\)",
                "（来源链接未能核实）",
                text,
            )
            text = re.sub(
                escaped + r"""[^\s<>"'，。；、！？）】`]*""",
                "（来源链接未能核实）",
                text,
            )
        return text

    @staticmethod
    def _blank_matches(pattern: re.Pattern[str], value: str) -> str:
        return pattern.sub(
            lambda match: " " * len(match.group(0)),
            value,
        )

    @classmethod
    def _mask_non_candidate_spans(
        cls,
        value: str,
        *,
        mask_bare_years: bool = True,
    ) -> str:
        masked = cls._blank_matches(_URL_SPAN, str(value or ""))
        masked = cls._blank_matches(_CITATION, masked)
        masked = cls._blank_matches(_DATE_VALUE, masked)
        masked = cls._blank_matches(_TIME_VALUE, masked)
        if mask_bare_years:
            masked = cls._blank_matches(_BARE_YEAR, masked)
        return masked

    @classmethod
    def _date_tokens(cls, value: str) -> set[str]:
        base = cls._blank_matches(_URL_SPAN, str(value or ""))
        base = cls._blank_matches(_CITATION, base)
        tokens = {
            cls._normalize_date_token(match.group(0))
            for match in _DATE_VALUE.finditer(base)
        }
        without_dates = cls._blank_matches(_DATE_VALUE, base)
        tokens.update(
            cls._normalize_date_token(match.group(0))
            for match in _BARE_YEAR.finditer(without_dates)
        )
        return {token for token in tokens if token}

    @staticmethod
    def _normalize_number_token(value: str) -> str:
        return (
            re.sub(r"[\s,]", "", str(value or ""))
            .casefold()
            .replace("％", "%")
        )

    @staticmethod
    def _normalize_date_token(value: str) -> str:
        parts = re.findall(r"\d+", str(value or ""))
        if len(parts) >= 3:
            return (
                f"{int(parts[0]):04d}"
                f"{int(parts[1]):02d}{int(parts[2]):02d}"
            )
        if len(parts) == 2:
            return f"{int(parts[0]):04d}{int(parts[1]):02d}"
        if parts:
            return f"{int(parts[0]):04d}"
        return ""

    @classmethod
    def _query_anchors(cls, user_text: str) -> tuple[str, ...]:
        cleaned = _QUERY_FILLER.sub(" | ", str(user_text or ""))
        anchors: list[str] = []
        for raw in re.split(r"[|，,。！？!?：:；;、/\s]+", cleaned):
            anchor = raw.strip(" \"'“”‘’()（）[]【】")
            folded = anchor.casefold()
            if len(anchor) < 2 or folded in _QUERY_ANCHOR_STOP_TERMS:
                continue
            if (
                _DATE_VALUE.fullmatch(anchor)
                or _BARE_YEAR.fullmatch(anchor)
            ):
                continue
            if not re.search(r"[\u4e00-\u9fffA-Za-z]", anchor):
                continue
            if folded not in anchors:
                anchors.append(folded)
        anchors.sort(key=len, reverse=True)
        return tuple(anchors)

    @staticmethod
    def _evidence_items(
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = []
        for name, content in outcomes:
            if name == "web_search" and content.get("ok") is True:
                results = content.get("results")
                if not isinstance(results, list):
                    continue
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip()
                    if not url:
                        continue
                    title = str(item.get("title") or "").strip()
                    snippet = str(item.get("snippet") or "").strip()
                    if title:
                        items.append((title, url))
                    if snippet:
                        items.append((snippet, url))
                continue
            if name == "inspect_image":
                if content.get("ok") is not True:
                    continue
                url = str(content.get("image_url") or "").strip()
                answer = str(content.get("answer") or "").strip()
                if url and answer:
                    items.append((answer, url))
                continue
            if name != "web_fetch" or content.get("ok") is not True:
                continue
            url = str(
                content.get("final_url") or content.get("url") or ""
            ).strip()
            body = str(content.get("content") or "").strip()
            if url and body:
                items.append((body, url))
        return items

    @staticmethod
    def _evidence_for_outcome_url(
        url: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> dict[str, Any]:
        target = normalize_research_url(url) or str(url or "").strip()
        for name, content in outcomes:
            if name not in {"web_fetch", "inspect_image"}:
                continue
            if content.get("ok") is not True:
                continue
            urls = (
                content.get("final_url"),
                content.get("url"),
                content.get("image_url"),
            )
            normalized_urls = {
                normalize_research_url(str(item or ""))
                for item in urls
                if item
            }
            if target not in normalized_urls:
                continue
            metadata = content.get("metadata")
            raw_evidence = (
                metadata.get("evidence_source")
                if isinstance(metadata, Mapping)
                else None
            )
            audit = web_auth_audit(target)
            return normalize_evidence_source(
                raw_evidence,
                fallback_url=target,
                fallback_transport=str(
                    content.get("renderer") or "static"
                ),
                fallback_access_mode=audit["access_mode"],
                fallback_auth_profile=audit["auth_profile"],
                title=str(content.get("title") or ""),
                content_type=str(content.get("content_type") or ""),
            )
        return search_snippet_evidence()

    @staticmethod
    def _split_evidence_sentences(value: str) -> list[str]:
        return [
            " ".join(part.split()).strip()
            for part in re.split(r"[。！？!?\n；;]+", str(value or ""))
            if part.strip()
        ]

    @staticmethod
    def _candidate_gap(
        sentence: str,
        value_span: tuple[int, int],
        anchor_span: tuple[int, int],
    ) -> int:
        value_start, value_end = value_span
        anchor_start, anchor_end = anchor_span
        if value_end <= anchor_start:
            gap = sentence[value_end:anchor_start]
        elif anchor_end <= value_start:
            gap = sentence[anchor_end:value_start]
        else:
            return 0
        gap = _VALUE_GAP_FILLER.sub("", gap)
        gap = re.sub(r"[\s，,。；;：:、()（）\[\]【】]+", "", gap)
        return len(gap)

    @classmethod
    def _sentence_candidates(
        cls,
        sentence: str,
        anchors: tuple[str, ...],
        *,
        date_requested: bool,
        quantity_requested: bool,
    ) -> list[tuple[tuple[int, int, int], str]]:
        base = cls._blank_matches(_URL_SPAN, sentence)
        base = cls._blank_matches(_CITATION, base)
        if _OVERCONSERVATIVE_ANSWER.search(base):
            return []
        folded = base.casefold()
        anchor_hits: list[tuple[int, int, int, str]] = []
        for anchor in anchors:
            for match in re.finditer(re.escape(anchor), folded):
                anchor_hits.append(
                    (match.start(), match.end(), len(anchor), anchor)
                )
        if not anchor_hits:
            return []

        values: list[tuple[int, int, str]] = []
        if date_requested:
            for match in _DATE_VALUE.finditer(base):
                values.append(
                    (
                        match.start(),
                        match.end(),
                        sentence[match.start() : match.end()],
                    )
                )
            date_free = cls._blank_matches(_DATE_VALUE, base)
            for match in _BARE_YEAR.finditer(date_free):
                values.append(
                    (
                        match.start(),
                        match.end(),
                        sentence[match.start() : match.end()],
                    )
                )
        else:
            date_free = cls._blank_matches(_DATE_VALUE, base)

        if quantity_requested:
            number_source = cls._blank_matches(_TIME_VALUE, date_free)
            number_source = cls._blank_matches(_BARE_YEAR, number_source)
            for match in _NUMBER_VALUE.finditer(number_source):
                values.append(
                    (
                        match.start(),
                        match.end(),
                        sentence[match.start() : match.end()],
                    )
                )

        ranked: list[tuple[tuple[int, int, int], str]] = []
        matched_anchors = len({hit[3] for hit in anchor_hits})
        for start, end, raw_value in values:
            raw_value = raw_value.strip()
            if not raw_value:
                continue
            nearest = min(
                anchor_hits,
                key=lambda hit: (
                    cls._candidate_gap(
                        sentence,
                        (start, end),
                        (hit[0], hit[1]),
                    ),
                    -hit[2],
                ),
            )
            gap = cls._candidate_gap(
                sentence,
                (start, end),
                (nearest[0], nearest[1]),
            )
            if gap > _MAX_CANDIDATE_GAP:
                continue
            ranked.append(
                ((matched_anchors, -gap, nearest[2]), raw_value)
            )
        return ranked

    @classmethod
    def _tool_candidates(
        cls,
        user_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> list[tuple[str, str]]:
        anchors = cls._query_anchors(user_text)
        if not anchors:
            return []
        date_requested = bool(_DATE_REQUEST.search(user_text))
        quantity_requested = bool(_QUANTITY_REQUEST.search(user_text))
        ranked: list[tuple[tuple[int, int, int], str, str]] = []
        for text, url in cls._evidence_items(outcomes):
            for sentence in cls._split_evidence_sentences(text):
                for rank, value in cls._sentence_candidates(
                    sentence,
                    anchors,
                    date_requested=date_requested,
                    quantity_requested=quantity_requested,
                ):
                    ranked.append((rank, value, url))
        if not ranked:
            return []

        ranked.sort(key=lambda item: item[0], reverse=True)
        best_rank = ranked[0][0]
        min_gap = -best_rank[1]
        candidates: list[tuple[str, str]] = []
        seen_values: set[str] = set()
        for rank, value, url in ranked:
            if rank[0] != best_rank[0] or -rank[1] > min_gap + 1:
                continue
            key = cls._normalize_number_token(value)
            if not key or key in seen_values:
                continue
            seen_values.add(key)
            candidates.append((value, url))
            if len(candidates) == 3:
                break
        return candidates

    @classmethod
    def _answer_has_tool_candidate(
        cls,
        user_text: str,
        final_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> bool:
        evidence = "\n".join(
            text for text, _url in cls._evidence_items(outcomes)
        )
        if not evidence.strip():
            return False
        answer = str(final_text or "")
        date_requested = bool(_DATE_REQUEST.search(user_text))

        answer_numbers = {
            cls._normalize_number_token(match.group(0))
            for match in _NUMBER_VALUE.finditer(
                cls._mask_non_candidate_spans(answer)
            )
        }
        evidence_numbers = {
            cls._normalize_number_token(match.group(0))
            for match in _NUMBER_VALUE.finditer(
                cls._mask_non_candidate_spans(evidence)
            )
        }
        if (answer_numbers & evidence_numbers) - {""}:
            return True

        if date_requested:
            evidence_dates = cls._date_tokens(evidence)
            for answer_date in cls._date_tokens(answer):
                if any(
                    evidence_date.startswith(answer_date)
                    or answer_date.startswith(evidence_date)
                    for evidence_date in evidence_dates
                ):
                    return True

        evidence_without_urls = cls._blank_matches(_URL_SPAN, evidence)
        for match in _QUOTED_VALUE.finditer(answer):
            value = match.group(1).strip()
            if (
                len(value) >= 2
                and "http" not in value.casefold()
                and not _OVERCONSERVATIVE_ANSWER.search(value)
                and value.casefold() in evidence_without_urls.casefold()
            ):
                return True

        evidence_latin = {
            token
            for token in re.findall(
                r"[a-z][a-z0-9_.-]{1,}",
                evidence_without_urls.casefold(),
            )
        }
        answer_without_urls = cls._blank_matches(_URL_SPAN, answer)
        for token in re.findall(
            r"[a-z][a-z0-9_.-]{1,}",
            answer_without_urls.casefold(),
        ):
            if token in evidence_latin:
                return True

        folded_answer = answer_without_urls.casefold()
        for match in _EXPLICIT_RELATION_VALUE.finditer(
            evidence_without_urls
        ):
            value = match.group(1).strip("“”\"'《》()（）")
            if (
                len(value) >= 2
                and not _OVERCONSERVATIVE_ANSWER.search(value)
                and value.casefold() in folded_answer
            ):
                return True
        return False

    @classmethod
    def _repair_degree_wording(
        cls,
        user_text: str,
        final_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> str:
        evidence = [str(user_text or "")]
        for name, content in outcomes:
            if name == "web_search" and content.get("ok") is True:
                results = content.get("results")
                if isinstance(results, list):
                    evidence.extend(
                        str(item.get("snippet") or "")
                        for item in results
                        if isinstance(item, dict)
                    )
            elif name == "web_fetch" and content.get("ok") is True:
                evidence.append(str(content.get("content") or ""))
        if not _DEGREE_EVIDENCE.search("\n".join(evidence)):
            return final_text
        return _DEGREE_ABSENCE.sub("本科在读（学士阶段）", final_text)

    def _apply_answer_strategy(
        self,
        user_text: str,
        final_text: str,
        outcomes: list[tuple[str, dict[str, Any]]],
        research: WebResearchState,
        emit: Callable[..., None],
    ) -> str:
        final_text = self._repair_degree_wording(
            user_text,
            final_text,
            outcomes,
        )
        if not _OVERCONSERVATIVE_ANSWER.search(final_text):
            return final_text
        if self._answer_has_tool_candidate(
            user_text,
            final_text,
            outcomes,
        ):
            return final_text
        candidates = self._tool_candidates(user_text, outcomes)
        if not candidates:
            return final_text

        if len(candidates) == 1:
            value, url = candidates[0]
            evidence = self._evidence_for_outcome_url(url, outcomes)
            answer = value
            if evidence["class"] == "third_party":
                answer += (
                    "\n\n第三方标注，非官方主页直接读取"
                    f"（来源：{url}）。"
                )
            elif evidence["class"] == "public_mirror":
                answer += (
                    "\n\n公开镜像/备份，需核对是否与原帖一致"
                    f"（来源：{url}）。"
                )
        else:
            candidate_lines: list[str] = []
            for value, url in candidates:
                evidence = self._evidence_for_outcome_url(url, outcomes)
                candidate_lines.append(
                    f"- {value}（来源：{url}；{evidence['label']}）"
                )
            answer = "主要候选：\n" + "\n".join(candidate_lines)
        boundary = self._evidence_boundary_note(research, outcomes)
        emit(
            EventKind.STATUS,
            "检测到已有候选事实，已将候选答案置于首句。",
            {"candidate_first": True, "candidate_count": len(candidates)},
        )
        return answer.rstrip() + "\n\n" + boundary

    def _remember_tool_urls(
        self,
        trace: tuple[Mapping[str, Any], ...],
    ) -> None:
        self.session_tool_urls.update(collect_tool_urls(trace, ""))

    def _stop_message(
        self,
        reason: str,
        research: WebResearchState,
    ) -> str:
        if reason == "max_searches":
            return (
                "达到本轮搜索调用安全上限"
                f"（{research.limits.max_web_searches} 次）"
            )
        if reason == "max_fetches":
            return (
                "达到本轮抓取调用安全上限"
                f"（{research.limits.max_web_fetches} 次）"
            )
        if reason == "max_rounds":
            return (
                "达到本轮工具调用轮次安全上限"
                f"（{research.limits.max_tool_rounds} 轮）"
            )
        if reason == "model_finished":
            return self._model_finished_message(research)
        return stop_reason_message(reason)

    @staticmethod
    def _finalization_instruction(reason: str, message: str) -> str:
        return (
            "[系统检索状态]\n"
            f"检索阶段已结束，原因：{message}（{reason}）。\n"
            "请只依据上面的工具结果生成最终回答，不要再调用任何工具。\n"
            "必须做到：\n"
            "1. 明确区分哪些结论来自已读取正文，哪些仅来自搜索摘要；\n"
            "2. 如果工具结果中已有与问题直接相关的候选事实（数字、名称、日期、"
            "身份、学历状态等），第一句只写候选值本身，第二句或末尾再说明证据"
            "边界；不得把“最可信候选：”或“无法确认”放在第一句，也不得因"
            "未读到正文、正文不足、抓取失败或没有精确到日的快照而默认回答"
            "“无法确定”；\n"
            "3. 候选值必须来自工具结果；多个候选冲突时列出主要候选及来源；\n"
            "4. “大一在读”表述为“本科在读（学士阶段）”，不得写成没有学位；\n"
            "5. 保留真实来源 URL；完全没有相关结果时才说明未找到；\n"
            "6. inspect_image 的 answer 属于图片视觉证据，不得冒充网页正文；"
            "必须保留 image_url 并说明证据来自图片；不能辨认时保留低置信度"
            "或明确无法辨认；逐点比较结果必须保留，不得只写图例/坐标轴；"
            "视觉请求失败、截断或解析诊断必须原样说明，不得改写成“未找到”；\n"
            "7. 不得编造出处、发布日期或新闻事实；\n"
            "8. 多源证据分级：官方主页/原帖（登录或匿名）优先于官方公开 "
            "API/RSS、权威媒体转载、第三方数据平台、公开镜像和搜索摘要；"
            "第三方值必须标注“第三方标注/非官方主页直接读取”；官方与第三方"
            "或镜像冲突时必须同时列出双方的值和来源，不得静默择一。"
        )

    def _evidence_boundary_note(
        self,
        research: WebResearchState,
        tool_outcomes: list[tuple[str, dict[str, Any]]],
    ) -> str:
        fetched_pages = 0
        fetched_display: list[str] = []
        fetched_keys: set[str] = set()
        fetched_source_classes: set[str] = set()
        search_urls: list[str] = []
        failed_fetch_urls: list[str] = []
        visual_urls: list[str] = []
        for name, content in tool_outcomes:
            if name == "web_search" and content.get("ok") is True:
                results = content.get("results")
                if isinstance(results, list):
                    for item in results:
                        if not isinstance(item, dict):
                            continue
                        url = str(item.get("url") or "").strip()
                        if url and url not in search_urls:
                            search_urls.append(url)
                continue
            if name == "inspect_image":
                if content.get("ok") is True:
                    url = str(
                        content.get("final_url")
                        or content.get("image_url")
                        or ""
                    ).strip()
                    if url and url not in visual_urls:
                        visual_urls.append(url)
                continue
            if name != "web_fetch":
                continue
            if content.get("ok") is not True:
                url = str(
                    content.get("final_url") or content.get("url") or ""
                ).strip()
                if url and url not in failed_fetch_urls:
                    failed_fetch_urls.append(url)
                continue
            body = str(content.get("content") or "").strip()
            if len(body) < research.limits.min_valid_content_chars:
                url = str(
                    content.get("final_url") or content.get("url") or ""
                ).strip()
                if url and url not in failed_fetch_urls:
                    failed_fetch_urls.append(url)
                continue
            fetched_pages += 1
            final_url = str(
                content.get("final_url") or content.get("url") or ""
            ).strip()
            metadata = content.get("metadata")
            audit = web_auth_audit(final_url)
            evidence = normalize_evidence_source(
                (
                    metadata.get("evidence_source")
                    if isinstance(metadata, Mapping)
                    else None
                ),
                fallback_url=final_url,
                fallback_transport=str(
                    content.get("renderer") or "static"
                ),
                fallback_access_mode=audit["access_mode"],
                fallback_auth_profile=audit["auth_profile"],
                title=str(content.get("title") or ""),
                content_type=str(content.get("content_type") or ""),
            )
            fetched_source_classes.add(str(evidence["class"]))
            if final_url and final_url not in fetched_display:
                fetched_display.append(
                    f"{evidence['label']} {final_url}"
                )
            for raw_url in (
                content.get("final_url"),
                content.get("url"),
            ):
                value = str(raw_url or "").strip()
                if value:
                    fetched_keys.add(
                        normalize_research_url(value) or value
                    )

        parts: list[str] = []
        if fetched_pages:
            parts.append(
                f"已读取正文 {fetched_pages} 篇"
                f"（{'、'.join(fetched_display[:5])}）"
            )
            if "third_party" in fetched_source_classes:
                parts.append(
                    "其中第三方平台数据为第三方标注，"
                    "不是官方主页直接读取"
                )
            if "public_mirror" in fetched_source_classes:
                parts.append(
                    "其中公开镜像/备份不能冒充官方原文，"
                    "需与原帖核对"
                )
            if visual_urls:
                parts.append(
                    f"已读取图片视觉证据 {len(visual_urls)} 张"
                    f"（{'、'.join(visual_urls[:5])}）"
                )
        elif visual_urls:
            parts.append(
                f"本轮未获得有效网页正文，但已读取图片视觉证据 "
                f"{len(visual_urls)} 张（{'、'.join(visual_urls[:5])}）；"
                "图片结论不能冒充网页正文"
            )
        elif search_urls and failed_fetch_urls:
            parts.append(
                "已找到候选来源，但正文抓取失败或为空，这不是搜索无结果"
                f"（{'、'.join(failed_fetch_urls[:5])}）；"
                "以下回答不能视为已核验的原文结论"
            )
        else:
            parts.append(
                "本轮未获得有效正文，以下回答不能视为已核验的原文结论"
            )
        unfetched = [
            url
            for url in search_urls
            if (normalize_research_url(url) or url) not in fetched_keys
        ]
        if unfetched:
            parts.append(
                "以下候选仅来自搜索摘要，未读取正文"
                f"（{'、'.join(unfetched[:5])}）"
            )
        return "证据边界：" + "；".join(parts) + "。"

    def _build_research_fallback(
        self,
        research: WebResearchState,
        outcomes: list[tuple[str, dict[str, Any]]],
        reason: str,
    ) -> str:
        search_items: dict[str, dict[str, Any]] = {}
        fetched_items: list[dict[str, Any]] = []
        visual_items: list[dict[str, Any]] = []
        fetch_failed = False
        for name, content in outcomes:
            if name == "web_search" and content.get("ok") is True:
                results = content.get("results")
                if not isinstance(results, list):
                    continue
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip()
                    if url and url not in search_items:
                        search_items[url] = item
            elif name == "web_fetch":
                if content.get("ok") is True:
                    fetched_items.append(content)
                else:
                    fetch_failed = True
            elif name == "inspect_image" and content.get("ok") is True:
                visual_items.append(content)

        if reason in {"max_rounds", "max_searches", "max_fetches"}:
            first_line = (
                "已达到本轮工具调用上限，以下为基于已有结果的有限回答。"
            )
        else:
            first_line = (
                f"检索已停止（{self._stop_message(reason, research)}），"
                "以下为基于已有结果的有限回答。"
            )
        lines = [first_line]

        valid_fetched = [
            item
            for item in fetched_items
            if len(str(item.get("content") or "").strip())
            >= research.limits.min_valid_content_chars
        ]
        if fetched_items and not valid_fetched:
            fetch_failed = True
        if visual_items:
            lines.append("来自图片视觉证据（非网页正文，需保留图片 URL）：")
            for item in visual_items[:2]:
                image_url = str(item.get("image_url") or "").strip()
                answer = " ".join(
                    str(item.get("answer") or "").split()
                )[:_FINAL_EXCERPT_CHARS]
                confidence = item.get("confidence")
                detail = f"- 图片：{image_url or '未提供 URL'}"
                if confidence is not None:
                    detail += f"（视觉置信度 {confidence}）"
                if answer:
                    detail += f"\n  {answer}"
                lines.append(detail)
        if valid_fetched:
            lines.append("来自已读正文（节选，不能等同于完整页面）：")
            for item in valid_fetched[:3]:
                title = str(item.get("title") or "未命名页面").strip()
                url = str(
                    item.get("final_url") or item.get("url") or ""
                ).strip()
                excerpt = " ".join(
                    str(item.get("content") or "").split()
                )[:_FINAL_EXCERPT_CHARS]
                detail = f"- {title}"
                if url:
                    detail += f"：{url}"
                if excerpt:
                    detail += f"\n  {excerpt}"
                lines.append(detail)
        elif fetched_items:
            lines.append(
                "已请求页面，但没有获得达到有效长度阈值的正文；"
                "不能把以下摘要当作原文："
            )

        fetched_keys: set[str] = set()
        for fetched in fetched_items:
            for raw_url in (
                fetched.get("final_url"),
                fetched.get("url"),
            ):
                value = str(raw_url or "").strip()
                if value:
                    fetched_keys.add(
                        normalize_research_url(value) or value
                    )
        unfetched = [
            item
            for url, item in search_items.items()
            if (normalize_research_url(url) or url) not in fetched_keys
        ]
        if unfetched:
            if not valid_fetched:
                if fetch_failed:
                    lines.append(
                        "已找到候选来源，但正文抓取失败或为空；"
                        "这不是搜索无结果。以下仅为搜索摘要："
                    )
                else:
                    lines.append("未读取正文，以下仅为搜索摘要：")
            else:
                lines.append("以下候选未读取正文，仅能作为搜索摘要：")
            for item in unfetched[:5]:
                title = str(item.get("title") or "未命名结果").strip()
                url = str(item.get("url") or "").strip()
                snippet = " ".join(str(item.get("snippet") or "").split())
                detail = f"- {title}"
                if url:
                    detail += f"：{url}"
                if snippet:
                    detail += f"\n  {snippet}"
                lines.append(detail)

        if not valid_fetched and not unfetched and not visual_items:
            lines.append("没有获得可靠的网页结果，无法完成回答。")
        return "\n".join(lines)

    def _emit_tool_result(
        self,
        emit: Callable[..., None],
        result: Any,
    ) -> None:
        if result.search_result is not None:
            search_result: SearchToolResult = result.search_result
            emit(
                EventKind.SEARCH_RESULT,
                "搜索与清洗完成",
                {
                    "source": search_result.source,
                    "availability": search_result.availability,
                    "permission_status": search_result.permission_status,
                    "error": search_result.error,
                    "fallback_reason": search_result.fallback_reason,
                    "report": search_result.report.to_dict(),
                    "songs": [
                        song.to_dict() for song in search_result.songs
                    ],
                },
            )
        if result.download_result is not None:
            download_result = result.download_result
            if download_result.result is not None:
                emit(
                    EventKind.DOWNLOAD_RESULT,
                    "下载完成",
                    download_result.to_tool_content(),
                )
            elif download_result.cancelled:
                emit(EventKind.STATUS, "已取消下载")
            else:
                emit(EventKind.ERROR, download_result.error)

    @staticmethod
    def _build_tool_limit_answer(
        outcomes: list[tuple[str, dict[str, Any]]],
    ) -> str:
        """Compatibility wrapper for older callers/tests."""

        search_items: dict[str, dict[str, Any]] = {}
        fetched_items: list[dict[str, Any]] = []
        for name, content in outcomes:
            if name == "web_search" and content.get("ok") is True:
                results = content.get("results")
                if not isinstance(results, list):
                    continue
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip()
                    if url and url not in search_items:
                        search_items[url] = item
            elif name == "web_fetch" and content.get("ok") is True:
                fetched_items.append(content)

        lines = ["已达到本轮工具调用上限，以下为基于已有结果的有限回答。"]
        if fetched_items:
            lines.append("已读取的页面：")
            for item in fetched_items[:2]:
                title = str(item.get("title") or "未命名页面").strip()
                url = str(item.get("final_url") or item.get("url") or "").strip()
                excerpt = " ".join(str(item.get("content") or "").split())[:400]
                detail = f"- {title}"
                if url:
                    detail += f"：{url}"
                if excerpt:
                    detail += f"\n  {excerpt}"
                lines.append(detail)
        elif search_items:
            lines.append("未读取正文，以下仅为搜索摘要：")
            for item in list(search_items.values())[:5]:
                title = str(item.get("title") or "未命名结果").strip()
                url = str(item.get("url") or "").strip()
                snippet = " ".join(str(item.get("snippet") or "").split())
                detail = f"- {title}"
                if url:
                    detail += f"：{url}"
                if snippet:
                    detail += f"\n  {snippet}"
                lines.append(detail)
        else:
            lines.append("没有获得可靠的网页结果，无法完成回答。")
        return "\n".join(lines)

    def _offline_turn(
        self,
        user_text: str,
        emit: Callable[..., None],
        confirm_download: ConfirmationHandler | None,
    ) -> str:
        if _OFFLINE_WEB_PATTERN.search(user_text):
            text = (
                "当前为离线规则模式，无法执行真实网页搜索或正文抓取。"
                "web_search/web_fetch 需要可用的在线模型和外部网络；"
                "请恢复网络后重试。本次没有产生在线来源。"
            )
            emit(EventKind.ERROR, text)
            emit(EventKind.ASSISTANT_MESSAGE, text)
            return text

        download_match = _OFFLINE_DOWNLOAD_PATTERN.match(user_text)
        if download_match:
            song_id = int(download_match.group(1))
            result = self.tools.download_song(
                song_id,
                confirm=confirm_download,
                progress_callback=lambda downloaded, total: emit(
                    EventKind.DOWNLOAD_PROGRESS,
                    "正在下载",
                    {"downloaded": downloaded, "total": total},
                ),
            )
            if result.result is not None:
                emit(
                    EventKind.DOWNLOAD_RESULT,
                    "下载完成",
                    result.to_tool_content(),
                )
                return f"歌曲 {song_id} 已下载。"
            if result.cancelled:
                emit(EventKind.STATUS, "已取消下载")
                return "已取消下载。"
            emit(EventKind.ERROR, result.error)
            return f"下载失败：{result.error}"

        try:
            intent = parse_intent(user_text)
            search_result = self.tools.search_music(
                intent.keyword,
                intent.sort_by,
                intent.limit,
                "netease",
                prefer_mock=True,
            )
        except (IntentParseError, ValueError) as error:
            emit(EventKind.ERROR, str(error))
            return (
                f"{error}\n离线模式支持“国风 按热度 前15”"
                "或“下载 <歌曲ID>”。"
            )

        emit(
            EventKind.SEARCH_RESULT,
            "离线搜索与清洗完成",
            {
                "source": search_result.source,
                "fallback_reason": search_result.fallback_reason,
                "report": search_result.report.to_dict(),
                "songs": [song.to_dict() for song in search_result.songs],
            },
        )
        if not search_result.songs:
            text = "离线 Mock 数据中没有找到可用歌曲。"
        else:
            text = search_result.report.summary()
        emit(EventKind.ASSISTANT_MESSAGE, text)
        return text

    def _trim_history(self) -> None:
        if len(self.messages) <= _MAX_HISTORY_MESSAGES:
            return
        self.messages = _safe_history_window(
            self.messages,
            max_messages=_MAX_HISTORY_MESSAGES,
        )
