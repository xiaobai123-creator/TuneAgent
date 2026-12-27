# TuneAgent 项目进度与交接文档

> 最后更新：2026-12-27（Asia/Shanghai）
>
> 本文档是给新会话恢复上下文用的精简交接文件。只记录无法从代码、Git 历史
> 和仓库其他文档直接恢复的项目状态、外部成绩、当前进度与下一步计划；不再保留
> 逐轮开发的流水账。开工前仍应检查 `git status --short --branch`、
> `git log --oneline -10` 和当前测试结果。

## 1. 项目性质与考核背景

- TuneAgent 是“数据爬虫与清洗”课程的期末考核项目，使用 Harness Bench 平台跑分。
- 核心实现是 Python（`tuneagent/`），另有早期 TypeScript/Cordis 架构骨架
  （`apps/`、`packages/`、`profiles/`）作为设计参考，不参与主运行流程。
- **Harness Bench 单题硬限时已确认是 180 秒**，包含进程启动、模型调用、工具
  调用、最终整理与答案落盘。
- final v3 使用 `final2024-bench@v1` 题库：正式题目从题库随机抽取，平台不再
  提供逐题答案；v3 有两次提交机会，目前**已使用第一次，仅剩最后一次**。
- 本地 v2 题目和标准答案只用于机制回归与诊断，不得写死进代码、提示词或测试。
- 截止文档更新时，距离老师封榜最终结算约 **5 天**；当前提交成绩可能被最后一次
  覆盖，应按最坏情况规划。

## 2. 不可违反的长期原则（详见根目录 `AGENT.md`）

1. 禁止按具体题目、题号、答案、实体、账号、月份、URL 写死分支、提示词或测试。
2. 遵循渐进式披露与专业 Agent 设计：核心提示词只保留不变量，任务方法按需加载
   `playbooks/`，站点访问经验按需加载 `site_guides/`，不把站点细节堆进核心提示词。
3. 所有修复必须是可复用通用机制，并带通用回退和失败诊断。
4. 证据诚实：区分官方原帖/API、权威转载、第三方、搜索摘要、镜像/存档；排序类
   结论必须来自真实排序条目；未公开字段不编造；候选值优先并保留边界。
5. 安全合规：API Key/Cookie 不落盘、不输出、不外传；SSRF 边界、下载与版权限制
   继续保持。
6. 180 秒端到端 deadline 是硬约束：所有模型/工具/网络调用都受剩余时间约束，
   最终整理与 grounding 修正预留固定时间，超时前必须输出已有证据的有限回答。
7. 未经用户明确确认，不创建正式 Harness 成绩、不重跑、不消耗最后提交机会。
8. 用户工作流：方案 → 用户确认 → 实施 → 离线测试 → 汇报 diff → 用户确认后
   提交推送。每次修改若改变阶段、外部成绩、阻塞点或下一步，更新本文件。

## 3. 外部跑分与成绩记录

| 时间/阶段 | 平台/题库 | 结果 |
|---|---|---|
| 早期 3071 | `websearch-bench@v1` | 6/7（85.71%），交接时并列榜一，296k tokens / 212s |
| 2026-12-14 3072 | `websearch-bench@v1` / `run_gw3myltdet4s4pxdo5rvaq4jy6` | 5/5 执行成功，161,802 tokens / 131.34s；未记录最终正确率/排名 |
| 2026-12-14 3072 第三轮 | `websearch-bench@v1` | 用户确认全部执行通过，留有 v2 错题证据；未记录最终正确率/排名 |
| 2026-12-22 3072 | `websearch-bench@v2` / `run_agad5l46wfczqwuhu72kko3wrh` | 15/15 执行成功，877,396 tokens / 608.43s；未记录最终正确率/排名 |
| 本地两轮旧 v2 trace 复盘（非正式成绩） | `run_20261223_155320`（回收站）与 `run_20261223_232055` | 按老师标准答案推断约 6/15；仅用于问题归因 |
| 本地改进后 v2 复测（非正式成绩） | 交互式 CLI，v2 顺序 15 题 | 约 13/15 达到可用水平；Q1 分页统计仍不稳定，Q8 抖音官方字段未解决；Q13 已改善为候选优先 |
| **2026-12-27 第一次 v3（当前正式成绩）** | `final2024-bench@v1` / `run_knest7tu7prsebwz4d2tull2zz` | **20 题完成，正确率 50%**；当时排名第 8 / 榜上约 50 人，总人数 100+（排名会随更多提交变化） |

补充说明：

- v3 第一次跑分期间多道题因平台模型 API `APITimeoutError` 中断，`tuneagent-harness`
  拒绝提交离线降级结果并退出 1；平台判定该题未受理，需要用
  `harness-bench run --resume run_knest7tu7prsebwz4d2tull2zz -- "/root/.local/bin/tuneagent-harness"`
  续跑重做，部分题重试三次。最终整轮 20 题提交完成并显示 50%，按平台规则只在
  整轮交齐后计次；中断尝试不影响最终有效成绩，但会消耗时间和请求。
- v3 第一次本地完整 trace 在 `data/harness_runs/run_20261227_163308/`（36 个
  jsonl，含预检/冒烟测试，20 份为正式题 trace）。平台当前不开放逐题答案，因此
  错题只能依据本地 trace 的证据链推断。
- 第一次 v3 trace 暴露的主要高风险失分方向（推断）：
  1. **大型表格/全量数据整理题**（约 4 题）：只抓 1–2 页就输出大量表格数据，
     需要官方数据源/分页/API、批量抓取和逐行校验，不能凭记忆补全；
  2. **低置信度视觉/多图推理题**（约 3 题）：视觉置信度仅 0.2，历史人物、
     画作细节等识别失败导致整条推理链失败；
  3. **官方源 403/404/超时与多跳检索题**（约 3–4 题）：需要更可靠的存档/
     缓存/替代源回退与实体线索分解。
- v3 跑分前对 Q1/Q13 的本地复测（交互式 CLI）：
  - Q13 已能在第一句给出“所在地长沙”的第三方候选并说明年龄未公开，符合实际
    情况（实际昵称为“堆花🌸”，主页未公开标注年龄；属于老师的模糊提示词考点）；
  - Q1 仍只能给出页码/数量估算，尚未稳定得到精确 32。

## 4. 当前代码架构与关键能力

主要目录：

```text
tuneagent/
  agent/
    engine.py              Agent 循环、工具调度、答案策略、grounding
    research.py            自适应检索状态、预算/来源/关键来源、host 熔断
    llm_client.py          模型客户端、视觉调用、单次 timeout
    playbook_registry.py   按需加载 playbook 与 site guide
    playbooks/             通用任务 playbook（base/web_research/counting/visual/...）
    site_guides/           按平台按需加载的站点说明（知乎/微博/抖音/YouTube）
    image_inspect.py       图片安全抓取、多图、视觉证据解析
    image_variants.py      域名级图片高分辨率变体适配层
    trace_store.py         交互式 CLI 最近 25 条脱敏 trace
    tool_executor.py       工具 schema 与执行器
  platforms/
    web_fetch.py           静态/Playwright/Firecrawl 抓取、安全校验、错误分类、
                           有界重试、错误模板存档回退、srcset 高分辨率候选
    web_search.py          多源搜索（Tavily/DeepSeek/Bing/Firecrawl）+ RRF
    structured_data.py     通用 JSON 结构化摘要与排序是否生效检测
    web_auth.py            只读域限定 Cookie
    firecrawl_fetch.py     Firecrawl 搜索/抓取
  harness.py               Harness Bench headless 适配器与硬时限配置
scripts/                   CLI、watch、harness、评测与分析脚本
config/                    模型、排序、证据来源、采集器配置
tests/                     离线测试（本地 fixture/mock，不访问真实网络）
AGENT.md                   长期开发与改进约束（必须先读）
```

当前关键实现状态（全部已提交并推送）：

- **渐进式披露**：核心 `SYSTEM_PROMPT` 精简为不变量；每轮最多加载 2 个通用
  playbook + 1 个平台 site guide；`AgentTurnResult` 记录 `active_playbooks`
  与 `active_site_guides`。
- **180 秒硬 deadline**：
  - 平台硬限时 180s，进程启动即计时；内部硬截止 165s（安全边际 15s）；
  - 最终整理预留 40s；研究阶段 `max_turn_seconds=125`；
  - 主循环模型调用超时 ≤30s 且受研究截止裁剪；最终整理 ≤25s；grounding
    仅在剩余硬时间 >18s 时执行、≤15s；不足时确定性收尾；
  - 模型调用失败/超时会丢给离线 fallback，`tuneagent-harness` 检测到
    `OFFLINE_FALLBACK` 会主动拒绝提交（平台会标为未受理，可续跑）。
- **抓取鲁棒性**：
  - 统一失败分类、单 URL Harness 抓取总上限 15s、瞬时错误一次有界重试；
  - 按 host 连续 3 次瞬时失败触发本轮熔断；熔断拦截不消耗抓取预算；
  - 短错误模板页自动尝试公开存档回退并标记镜像证据；
  - 结构化 fetch diagnostics 写入工具结果与 trace。
- **页面与来源处理**：
  - `web_fetch` 支持 `urls` 批量读取（最多 10 页，仍逐页计预算），并兼容
    `url` 中逗号/空白分隔的多 URL；
  - Harness 与交互式 CLI 的 `max_web_fetches=12`、`max_web_searches=5`、
    `max_image_inspections=1`；
  - 搜索结果发布时间偏离目标年月的候选和社交帖子 URL 不进入关键来源；
  - JSON 响应生成 `structured_data_summary`（截断前基于完整内容生成）。
- **视觉管线**：
  - `VISION_MAX_TOKENS=4096`，支持环境变量 `TUNEAGENT_VISION_MAX_TOKENS`
    （上限 16384）；
  - `inspect_image` 支持仅传 `urls`，接受 `image_url_variants` 高分辨率变体
    并映射回原始候选；HTML 图片解析支持 `srcset/data-srcset` 最大候选优先；
  - 登录墙且站点配置了登录态时优先尝试带域限定 Cookie 的 Playwright，再判定
    访问边界；
  - 最终答案不再展示内部 `证据校验警告`/原始 `ungrounded_url`，清理 Markdown
    与编码 URL 残片；真实 violations 保留在结果与事件中。
- **Trace 持久化**：
  - 交互式 CLI：`data/traces/recent_turns.jsonl` 保留最近 **25** 条脱敏 trace；
  - Harness 逐题 trace：`data/harness_runs/` 按 30 分钟轮次归组，保留最近
    3 个 `run_*` 目录（更旧可能被移入回收站或清理）；
  - CLI 输入历史：`.tuneagent_history`（只存问题文本）。

## 5. 本地测试与运行方式

当前全量离线测试（2026-12-27 验证）：

```bash
FIRECRAWL_API_KEY="" FIRECRAWL_SEARCH_ENABLED=false \
  .venv/bin/python -m pytest -q
# 439 passed, 147 subtests passed
```

- 默认 `.env` 中已配置 Firecrawl Key/search 开关，直接跑全量测试可能触发
  `test_web_search` 的隔离失败（已知测试隔离问题），所以用上面的环境变量覆盖。
- Playwright 已安装到 `.venv` 和实际命令使用的 pipx 环境
  `/root/.local/share/pipx/venvs/tuneagent`（`playwright==1.66.1`），并验证
  Chromium 可启动；实际 `tuneagent` 命令 shebang 指向 pipx 环境。
- 常用入口：
  - 全局 CLI：`tuneagent`（安装脚本注册，实际使用 pipx 环境）；
  - 交互式 CLI：`python scripts/interactive_cli.py`；
  - headless Harness：`tuneagent-harness ...` 或 `scripts/harness_agent.py`；
  - 工程内测试/脚本使用 `.venv/bin/python`。
- 本地交互 CLI 与 Harness 的区别：交互 CLI 的 `max_web_searches=5`、
  `max_web_fetches=12`、`max_turn_seconds=150`（无平台 180s 硬限制上下文），
  Harness 使用 `HARNESS_AGENT_LIMITS` 的 125s 研究 + 40s 最终预留 + 165s
  内部硬截止。

## 6. 当前进度、已知问题与下一步

- **当前阶段**：已完成第一次 v3 跑分（50%，暂列第 8/50+），等待决定是否使用
  最后一次 v3 机会；距离封榜约 5 天。最后一次成绩可能覆盖当前成绩，应按最坏
  情况处理；不要在没有验证的情况下直接用最后一次。
- **已知弱项（按优先级）**：
  1. 大型表格/全量数据整理（v3 约 4 题高风险）——需要官方数据源发现、分页/
     批量抓取、表格提取与完整性校验；
  2. 官方源 403/404/超时/验证墙回退与多跳实体检索；
  3. 低置信度视觉/多图推理（历史人物、画作细节等）；
  4. v2 Q1 分页日期统计仍需精确化（虽然 v3 已换题库，但属于通用能力）；
  5. 平台模型 API 偶发 `APITimeoutError` 导致题目需 resume 重做（不影响最终
     有效成绩，但消耗时间/额度；当前 Harness 拒绝离线降级提交是刻意安全策略）。
- **建议下一步（5 天计划）**：
  1. Day 1：表格/全量数据任务通用流程与测试；
  2. Day 2：官方源失败回退、存档/缓存/替代源与检索预算；
  3. Day 3：低置信度视觉/多图复核与线索反查；
  4. Day 4：全量回归与本地验证，检查 v2 基准与 trace 覆盖；决定是否使用最后
     一次 v3；
  5. Day 5：如决定提交，预留缓冲，避免拖到封榜最后一刻。
- **go/no-go 标准**：目标类别有可验证改善、核心能力无回退、全量测试通过才提交
  最后一次 v3；否则保留当前 50% 成绩。提交前需获得用户明确确认。
- 没有正式授权时，不执行 `harness-bench run` / `--rerun` / 消耗提交机会。

## 7. 关键文件与数据位置

| 路径 | 内容 |
|---|---|
| `AGENT.md` | 长期约束与原则（必读） |
| `README.md` | 项目使用说明、命令、配置 |
| `docs/architecture.md`、`docs/harness-bench.md` 等 | 技术细节与专项文档 |
| `docs/progress.md` | 本交接文档 |
| `data/harness_runs/run_20261227_163308/` | 第一次 v3 `final2024-bench@v1` 本地完整 trace（20 正式题 + 预检/冒烟） |
| `data/harness_runs/run_*/` | Harness 逐题 trace；只保留最近 3 个轮次目录 |
| `data/traces/recent_turns.jsonl` | 交互式 CLI 最近 25 条脱敏问答 trace |
| `.tuneagent_history` | 交互式 CLI 输入历史（仅问题文本） |
| `data/evals/` | 历史 30 题内部评测/回归输出（非正式成绩） |

当前 Git 状态（文档更新前）：`main` 与 `origin/main` 同步，工作区干净，
最近关键提交：

- `4c7e6c1 fix: guide paginated counting and fuzzy alias search`
- `389520c fix: add batch URL handling, trace retention and answer cleanup`
- `2e189c4 fix: sanitize internal grounding warnings from final answers`
- `1384261 feat: add structured site guidance, batch page fetch and source period filters`
- `e6ae670 feat: add progressive disclosure playbooks, hard deadlines and fetch resilience`

## 8. 维护规则

- 小改动若只是可复现的代码差异，不复制到本文件；只有改变阶段、外部成绩、
  当前阻塞点、已知弱项、下一步计划或重要取舍时才更新。
- 外部平台信息（参赛 ID `HB-36FF1`、成绩、排名、run ID、用时）只在本文件维护。
- 新一轮正式跑分后更新成绩表，并把已解决/仍存在的问题移入历史或删除。
- 记录结论时说明证据来源（如“来自本地 trace 复盘”或“用户提供”），避免把
  推断写成已确认事实。
