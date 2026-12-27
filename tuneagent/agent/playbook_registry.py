"""On-demand, generic task playbooks for progressive disclosure.

The core system prompt only carries repository-wide invariants. Task guidance is
loaded from small Markdown playbooks selected by generic task intent, so each
turn receives a short, relevant instruction set instead of one monolithic
prompt. Playbooks must never contain benchmark-specific questions, entities,
answers, months, or URLs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

PLAYBOOK_DIR = Path(__file__).resolve().with_name("playbooks")
SITE_GUIDE_DIR = Path(__file__).resolve().with_name("site_guides")
MAX_PLAYBOOKS_PER_TURN = 2
MAX_SITE_GUIDES_PER_TURN = 1

_PLAYBOOK_TITLES = {
    "web_research": "联网资料检索通用方法",
    "counting_lists": "列表、分页与时段统计通用方法",
    "visual_evidence": "视觉证据读取通用方法",
    "entity_ranking": "人物资料、排序与最高值类问题通用方法",
    "history_changes": "历史记录、更新日志与旧页面通用方法",
    "ambiguity_planning": "模糊查询与出处类问题规划",
    "structured_sources": "结构化数据与动态/受保护站点访问通用方法",
}
_SITE_GUIDE_TITLES = {
    "zhihu": "知乎公开资料访问说明",
    "weibo": "微博公开资料访问说明",
    "douyin": "抖音公开资料访问说明",
    "youtube": "YouTube 公开频道资料访问说明",
}
_SITE_GUIDE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("zhihu", ("知乎", "zhihu.com")),
    ("weibo", ("微博", "weibo.cn", "weibo.com")),
    ("douyin", ("抖音", "douyin.com", "iesdouyin.com")),
    ("youtube", ("youtube", "youtu.be")),
)

# Generic task-intent lexicons. Keep these abstract: no benchmark entities,
# answers, account names, dates, or fixed URLs.
_VISUAL_RE = re.compile(
    r"(?:图片|图像|截图|图表|曲线图|折线图|柱状图|条形图|饼图|榜单图|"
    r"海报|照片|这张图|这幅图|看图|图中的|图里|\b(?:gif|image|photo|"
    r"screenshot|chart|graph|plot|diagram)\b)",
    re.IGNORECASE,
)
_COUNTING_RE = re.compile(
    r"(?:统计|计数|多少条|多少篇|多少项|总共有|共发布|数量|列表页|分页|"
    r"翻页|日期区间|时间段|某时间段|逐条)",
    re.IGNORECASE,
)
_RANKING_RE = re.compile(
    r"(?:获赞最高|赞同最多|点赞最高|最多赞|获赞数第一|播放量最高|"
    r"观看次数最高|热度最高|排名第一|第一作者|粉丝互动榜|互动榜单|"
    r"榜单|排行榜|排行|最热门|top\s*\d+|主页公开|个人主页|公开标注|"
    r"所在地|年龄|主页.*(?:标注|显示))",
    re.IGNORECASE,
)
_HISTORY_RE = re.compile(
    r"(?:更新日志|更新记录|更新日期|修订|变更记录|修改记录|History|"
    r"Change\s*log|Source\s*字段|发布日期|发布时间|实际举行|报告日期|"
    r"旧版|历史版本|存档|归档|原始字段)",
    re.IGNORECASE,
)
_AMBIGUITY_RE = re.compile(
    r"(?:出处|最早|原视频|原帖|热梗|梗|谐音|错别字|别名|绰号|网名|"
    r"口语化|缺少上下文|网页版链接)",
    re.IGNORECASE,
)
_STRUCTURED_RE = re.compile(
    r"(?:开放数据|公开数据|结构化数据|数据接口|第三方数据|数据平台|"
    r"统计平台|官方\s*API|公开\s*API|API\s*返回|登录墙|安全验证)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Playbook:
    playbook_id: str
    title: str
    content: str


@lru_cache(maxsize=32)
def _read_playbook_file(name: str) -> str:
    path = PLAYBOOK_DIR / name
    return path.read_text(encoding="utf-8").strip()


@lru_cache(maxsize=32)
def load_playbook(playbook_id: str) -> Playbook:
    """Load one packaged playbook by stable identifier."""

    filename = playbook_id if playbook_id.endswith(".md") else f"{playbook_id}.md"
    key = Path(filename).stem
    title = _PLAYBOOK_TITLES.get(key, key)
    return Playbook(
        playbook_id=key,
        title=title,
        content=_read_playbook_file(filename),
    )


@lru_cache(maxsize=1)
def base_system_prompt() -> str:
    """Return the short invariant system prompt shared by every turn."""

    return load_playbook("base").content


@lru_cache(maxsize=32)
def load_site_guide(guide_id: str) -> Playbook:
    """Load one on-demand domain guide by stable identifier."""

    filename = guide_id if guide_id.endswith(".md") else f"{guide_id}.md"
    key = Path(filename).stem
    path = SITE_GUIDE_DIR / filename
    return Playbook(
        playbook_id=f"site:{key}",
        title=_SITE_GUIDE_TITLES.get(key, key),
        content=path.read_text(encoding="utf-8").strip(),
    )


def select_site_guides(
    user_text: str,
    *,
    max_guides: int = MAX_SITE_GUIDES_PER_TURN,
) -> tuple[Playbook, ...]:
    """Select at most one generic domain guide when the turn names a platform."""

    if max_guides <= 0:
        return ()
    text = " ".join(str(user_text or "").split()).casefold()
    if not text:
        return ()
    for guide_id, markers in _SITE_GUIDE_RULES:
        if any(marker.casefold() in text for marker in markers):
            try:
                return (load_site_guide(guide_id),)[:max_guides]
            except OSError:
                return ()
    return ()


def detect_task_modes(
    user_text: str,
    *,
    image_intent: bool = False,
    web_intent: Any = None,
) -> tuple[str, ...]:
    """Return ordered generic playbook ids relevant to the user's request."""

    text = " ".join(str(user_text or "").split())
    if not text:
        return ()
    modes: list[str] = []
    if image_intent or _VISUAL_RE.search(text):
        modes.append("visual_evidence")
    if _COUNTING_RE.search(text):
        modes.append("counting_lists")
    if _RANKING_RE.search(text):
        modes.append("entity_ranking")
    if _HISTORY_RE.search(text):
        modes.append("history_changes")
    if _AMBIGUITY_RE.search(text) or (
        web_intent is not None
        and "origin" in tuple(getattr(web_intent, "categories", ()) or ())
    ):
        modes.append("ambiguity_planning")
    if _STRUCTURED_RE.search(text):
        modes.append("structured_sources")
    return tuple(dict.fromkeys(modes))


def select_playbooks(
    user_text: str,
    *,
    web_intent: Any = None,
    image_intent: bool = False,
    max_playbooks: int = MAX_PLAYBOOKS_PER_TURN,
) -> tuple[Playbook, ...]:
    """Select a small, deterministic set of playbooks for one turn.

    Research guidance is always attached when the request is likely to need
    web/tool evidence. At most one specialised playbook is added so the prompt
    stays small and focused.
    """

    if max_playbooks <= 0:
        return ()
    modes = detect_task_modes(
        user_text,
        image_intent=image_intent,
        web_intent=web_intent,
    )
    needs_research = bool(
        modes
        or image_intent
        or (web_intent is not None and bool(getattr(web_intent, "required", False)))
    )
    selected_ids: list[str] = []
    if needs_research:
        selected_ids.append("web_research")
    for mode in modes:
        if mode in selected_ids:
            continue
        selected_ids.append(mode)
        break
    selected_ids = selected_ids[: max(1, int(max_playbooks))]
    return tuple(load_playbook(playbook_id) for playbook_id in selected_ids)


def build_system_prompt(
    user_text: str,
    *,
    web_intent: Any = None,
    image_intent: bool = False,
    extra_constraints: str = "",
) -> tuple[str, tuple[str, ...]]:
    """Build the per-turn system prompt and return active playbook ids."""

    playbooks = select_playbooks(
        user_text,
        web_intent=web_intent,
        image_intent=image_intent,
    )
    sections = [base_system_prompt()]
    for playbook in playbooks:
        sections.append(
            f"## 按需加载的操作指引：{playbook.title}\n{playbook.content}"
        )
    for guide in select_site_guides(user_text):
        sections.append(
            f"## 按需加载的站点说明：{guide.title}\n{guide.content}"
        )
    if extra_constraints.strip():
        sections.append(extra_constraints.strip())
    return "\n\n".join(sections).strip() + "\n", tuple(
        playbook.playbook_id for playbook in playbooks
    )
