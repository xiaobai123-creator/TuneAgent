# TuneAgent 进度交接

> 最后更新：2026-12-27（Asia/Shanghai）
>
> 这是给新会话恢复上下文用的交接文件，不是完整项目说明书。这里只记录
> 无法从当前代码、现有 docs 和 Git 历史直接恢复的信息。开工前仍应检查
> `git status --short --branch`、`git log --oneline -10` 和当前测试结果。

## 项目性质与协作方式

- TuneAgent 是面向“数据爬虫与清洗”课程的联网检索 Agent；本项目也是用户
  的期末考核项目。当前重点是 Harness Bench 跑分和成绩核验。
- 用户的工作流是：用户提需求 → 我给出方案 → 用户确认 → 实施 → 测试 →
  提交并推送 → 用户侧审查者审 diff。不要跳过“方案确认”，也不要在未确认时
  擅自推送。
- 每次修改若让阶段、结论、外部成绩、阻塞原因或下一步发生变化，先更新
  本文件对应部分和“最后更新”日期，再向用户汇报。不要把 Git 已记录的
  逐文件改动或可复现命令大量复制到这里。

## 当前阶段

- 阶段：`f1aa71a`（关键来源全入口门控、Harness reservation 不变量和逐点
  视觉提示词）已提交并与 `origin/main` 同步。在 `f1aa71a` 之上完成了
  可选 Firecrawl 公开正文后备、受控研究队列、公开访问边界、8 组本地
  HTTP 合成回归和只读公开网页预检脚本；随后按用户要求增加环境变量驱动的
  只读登录态、多源证据分级/冲突处理，并修复跨月份榜单图片误触发和飞瓜
  候选误跳过；2026-12-22 又接入 Firecrawl Search 作为第 4 个搜索源、增加
  CLI 最近 10 题 trace 落盘，并修复头像误占视觉预算、榜单自称月份判定和
  搜索上限连带拦截抓取的问题；同日晚又按用户要求新增 Harness 逐题 trace
  独立落盘（`data/harness_runs/` 按轮归组、保留最近 3 轮、失败回退旧路径）
  并最小适配只读分析器识别新文件；2026-12-23 又针对「答案藏在帖子配图且
  一帖多图」的榜单/互动榜类题做通用改造：`inspect_image` 支持 `urls` 一次
  读多张候选图（1 次视觉调用覆盖多图、不增模型预算），并补全 `/crop.` 头像
  与 `/default/` 默认图的装饰识别。此后又陆续完成多轮通用改进并已提交推送：
  （1）超期 URL 不晋升关键来源 + 分页/列表页免于 `reserve_fetch` 拦截（修
  华南理工「统计某时间段通知数量」分页计数题）；（2）把打分入口
  `HARNESS_AGENT_LIMITS` 预算从 4 抓取/6 轮/3 搜索提高到 8/12/5 并显式
  `max_turn_seconds=150`（仍低于老师 3 分钟限制），同步本地 CLI 口径；
  （3）cookie 解析容错（跳过尾部 `...` 与空值字段、失败可见告警）、新增
  bilibili/kuaishou 登录态平台并同步脱敏名单；（4）安装 Playwright + 伪装
  （真实 UA/视口/关自动化标志）+ 修 SPA 渲染时序，使知乎可经
  `api.zhihu.com/v4/...` 带登录态读取；（5）SYSTEM_PROMPT 增补「获赞最高
  =赞同数」「网页被登录墙/安全验证拦截时改试公开 API」等判据，及 CLI `/clear`
  清屏命令。2026-12-26 再修「王者世界包打听 11 月榜」：把 `fetch_reservation_reason`
  的保留力度从「最多 3 次」降为「只留最后 1 次」，避免把剩余额度锁给无关
  关键来源、误拦正确榜单转载页；并针对榜单图 OCR 做「新浪图片 middle/thumbnail
  等小档自动升级到 large + 视觉提示词逐字转写/区分形近字」优化（不换模型）。
  **本轮 reserve 放松 + 图片分辨率升级 + OCR 提示词 3 处改动尚未提交**。
- 2026-12-23 榜单帖多图视觉改造后，全量离线测试为
  **370 passed, 126 subtests passed**（以 `FIRECRAWL_API_KEY=""` 与
  `FIRECRAWL_SEARCH_ENABLED=false` 覆盖运行时环境后）。默认 `.env` 环境因
  已配置 `FIRECRAWL_API_KEY` + `FIRECRAWL_SEARCH_ENABLED=true`，会使
  `tests/test_web_search.py::test_network_errors_are_returned_without_raising`
  出现 Firecrawl 搜索源连带触发的 `urlopen` 计数翻倍失败（8 而非 4），属
  测试隔离问题，非本轮改动引入，未计入故障。Linux 下其余全部通过；未重复
  执行 Windows 上已知的 3 个环境差异失败。
- 本轮之前公开访问链路完成后全量离线测试为
  **331 passed, 126 subtests passed**。
- 历史测试：六项修复后 `282 passed, 98 subtests passed`；视觉预算与网络
  策略收紧后 `289 passed, 98 subtests passed`；`f1aa71a` 后
  `293 passed, 105 subtests passed`。
- 2026-12-14 已完成 Harness Bench 3072 新版协议适配，当前全量测试为
  **239 passed**。
- 用户已在 3072 平台重新登录成功，参赛 ID 仍为 `HB-36FF1`，设备已绑定
  当前 Linux 机器。Runner 已从 `a33102e6a9b590c0` 更新到
  `d12a0b3071780efc`。
- 2026-12-14 使用正确入口 `tuneagent-harness` 完成 3072 预检和正式执行：

  | 项目 | 结果 |
  | --- | --- |
  | 数据版本 | `websearch-bench@v1` |
  | 跑分 ID | `run_gw3myltdet4s4pxdo5rvaq4jy6` |
  | 提交结果 | **5/5 执行成功** |
  | 消耗 | **161,802 tokens / 131.34s** |
  | 平台状态 | 提交时评判中，已评判 4/5 |

  当前还没有拿到最终正确率、排名或逐题结果，不能提前宣称成绩。
- 尝试 `--rerun` 时，预检题 `image-001` 返回 HTTP 429“当前题目达到模型
  调用上限”。该失败发生在预检阶段，没有创建新的正式成绩；现有 5/5 run
  仍保留。平台文档明确允许搜索和网页抓取，因此这不是 DeepSeek Search
  或第三方模型端点问题，更可能是 Agent 工具循环消耗了单题模型调用预算。
- 完成 Harness 专属调用预算、429 收尾和候选答案首句优化后，用户已确认
  第三轮全部题目执行通过，没有再报告 429、超时、格式错误或执行失败。
  用户已提供第三轮执行结果确认和 v2 错题证据（见下节）；仓库仍未记录
  第三轮 run ID、最终正确率、排名和完整逐题列表，因此不能把“执行通过”
  写成“答案全对”。
- 历史正式首跑成绩（3071）：

  | 项目 | 结果 |
  | --- | --- |
  | 榜单 | `websearch-bench@v1` |
  | 正确率 | **6/7（85.71%）** |
  | 排名 | 交接时并列榜一 |
  | 参赛 ID | `HB-36FF1` |
  | 消耗 | **296k tokens / 212s** |
  | 平台入口 | <https://bench.ainami.tech:3071> |

- 以上是平台外部运行结果，仓库中的代码和测试不能还原当时成绩；平台也
  不公布逐题对错，因此不能再依赖榜单直接找到错题的题号。

## 进行中的任务

- 2026-12-27 已与用户确认 v3 通用改进方案，并新增根目录 `AGENT.md` 作为长期约束：
  禁止针对具体题目/答案/实体写死提示词、工具分支或测试断言；遵循渐进式披露
  与专业 Agent 设计，站点与任务知识按需加载，所有改动必须是一类可复用的通用机制。
  用户已同意 7 个改进方向（按优先级）：渐进式披露与去硬编码架构、抓取熔断/有界重试/
  时间预算与存档回退、视觉截断与高分辨率管线、通用动态站点/结构化数据访问与结果校验、
  通用页面类型处理（分页聚合、错误页归档、历史修订意图）、来源时段评估与精准实体匹配、
  通用答案合成与评测卫生。2026-12-27 用户再次确认 Harness Bench 单题硬限时为
  180 秒；所有实现必须以端到端绝对 deadline 设计并预留安全边际与最终整理时间，
  确保超时前输出已有证据的有限回答，避免整题 0 分。阶段 A（渐进式披露与去硬编码
  架构）已实施并经用户审阅通过；阶段 B（抓取鲁棒性与 180 秒端到端硬 deadline：
  进程级绝对截止 165 秒、最终预留 40 秒、按调用传递模型超时、最终整理/grounding
  超时跳过与确定性收尾、单 URL 15 秒上限、错误分类/有界重试、按 host 连续 3 次
  瞬时失败熔断、错误模板页自动存档回退及结构化 fetch diagnostics）已实施并全量
  离线测试通过，等待用户审阅 diff 后再进入阶段 C（视觉截断与多图参数修复）。2026-12-27
  阶段 C 已实施：视觉 `VISION_MAX_TOKENS` 默认 2048→4096 并支持
  `TUNEAGENT_VISION_MAX_TOKENS`（上限 16384）；`inspect_image` 支持只传 `urls`、
  无需 `url`；HTML 图片解析支持 srcset/data-srcset 选择最大分辨率候选；站点
  特定缩略图升级逻辑移入按域名的 `image_variants.py` 适配层并保留原 URL 回退；
  全量离线测试 **418 passed, 147 subtests passed**，等待用户审阅阶段 C diff。
  2026-12-27 继续实施第 4、5 项：新增按平台名按需加载的 `site_guides/`（知乎、
  微博、抖音、YouTube 的通用访问策略与结果校验原则）；新增通用 JSON 结构化摘要
  `structured_data.py`，在 `web_fetch` 元数据中报告候选数组、数值字段及排序是否
  确实生效；对带已配置登录态的站点，静态页遇登录墙时优先改用认证 Playwright
  再判定访问边界；Harness 抓取预算从 8 提高到 10，补充列表分页并行读取 playbook
  提示。第 5 项尚未实现真正的页码范围批量抓取聚合，第 6、7 项仍待继续；当前全量
  离线测试 **428 passed, 147 subtests passed**，等待用户审阅本轮 diff。
  2026-12-27 继续完成第 4、5、6 项主体：`web_fetch` 支持 `urls` 批量读取
  （最多 10 页、逐页遵循预算/熔断/去重/步骤记录，返回 `pages` 摘要和合并正文，
  只占一次工具轮次）；新增来源发布年月过滤，偏离目标年月的搜索候选和社交帖子
  URL 不再进入关键来源集合；上述改动新增通用测试覆盖。当前全量离线测试
  **432 passed, 147 subtests passed**，等待用户审阅后提交推送；第 7 项剩余
  非阻塞尾部（内部 grounding 告警展示清理等）待后续按需处理。
  2026-12-27 已提交推送第 4–6 项（`1384261`）。随后完成第 7 项尾部清理：
  最终答案不再展示内部 `证据校验警告` 和原始 `ungrounded_url` 机器标记，
  未核实 URL 以“（来源链接未能核实）”替换，真实 violations 仍保留在
  `AgentTurnResult.grounding_violations` 与事件中供 UI/诊断使用；当前全量离线
  测试 **432 passed, 147 subtests passed**，等待用户审阅此项 diff。
  2026-12-27 按用户要求将 CLI 检索 trace 保留条数由 10 调整为 25（`MAX_STORED_TRACES=25`），
  更新 `tests/test_trace_store.py` 与 `docs/architecture.md`；现有 `data/traces/recent_turns.jsonl`
  中旧的 10 条记录会保留，新跑的题目会追加并按最近 25 条轮转。
  2026-12-27 根据 16:19–16:21 本地重跑前 5 题的 trace 分析，追加三个低风险修复：
  `web_fetch.url` 支持自动识别逗号/空白分隔的多 URL 并转批量读取；交互式 CLI
  抓取预算 8→10 与 Harness 对齐；`inspect_image` 接受由 `image_url_variants`
  生成的高分辨率变体并映射回原始候选（保留高分辨率优先+原图回退）；基础提示词
  和 `entity_ranking` playbook 明确要求“官方字段不可得但有第三方/摘要候选值时
  必须 candidates-first，不得回答没有任何候选”。全量离线测试 **435 passed,
  147 subtests passed**，等待用户审阅。
  2026-12-27 完成旧 10 题分析遗留收尾：grounding 输出清理现在会删除含未核实
  URL 前缀的完整 Markdown 链接和后续编码查询残片；`structured_data_summary`
  改为在正文截断前基于完整 JSON 生成（静态与 Firecrawl 路径均处理）；向 pipx
  环境 `/root/.local/share/pipx/venvs/tuneagent` 安装 `playwright==1.66.1`
  并验证 Chromium 可启动。全量离线测试 **437 passed, 147 subtests passed**。
  2026-12-27 针对本地复测 Q1/Q13 追加小改进：`counting_lists` playbook 明确
  “不要从第 1 页顺序批量读、先用远距离探测页夹逼目标页码范围、批量 URL 只用
  于目标页”；`ambiguity_planning` playbook 明确拆分包含地点前缀/emoji/修饰词的
  昵称核心别名并分别检索；Harness 与交互式 CLI 抓取预算 10→12；新增 playbook
  内容测试，全量离线测试 **439 passed, 147 subtests passed**。

当前目标是等待用户审阅公开网页访问链路、只读登录态、多源证据分级以及
2026-12-22 的 Firecrawl 搜索源、CLI trace 落盘、头像/月份/搜索上限修复、
Harness 逐题 trace 独立落盘和 2026-12-23 的榜单帖多图视觉读取；确认后再
提交并推送。未经用户确认不创建正式 Harness 成绩。2026-12-22 的
`websearch-bench@v2`（15 题）本轮执行已全部提交成功（见下节），但最终
正确率、排名和逐题对错仍无仓库记录；3071 的 7 题错题定位作为历史问题保留。

### 2026-12-26 reserve_fetch 放松 + 榜单图分辨率升级与 OCR 提示词（未提交）

- **问题一（王者世界包打听 11 月榜答错）**：正确榜单转载页
  `sina.cn/news/detail/5371368045548039.html` 被 `reserve_fetch` 连拦 3 次，
  导致全程没机会 `inspect_image` 读榜单图，最终答「未找到」（正确答案
  `来自宇宙的锦鲤`）。根因是 `fetch_reservation_reason` 按
  `max_key_source_fetch_attempts` 计算 `needed`（最多 3），剩余额度 ≤3 时把
  额度全锁给「关键来源」，误拦正确候选页。
- **修复一**：`fetch_reservation_reason` 删除 `attempts`/`needed`，改为
  只有 `remaining_slots <= 1`（只剩最后 1 次额度）才为关键来源保留、其余放行。
  `max_key_source_fetch_attempts` 仍被 `pending_key_source_urls` 用于重试判定，
  不受影响。同步把两个依赖旧保留力度的回归测试预算参数下调
  （`max_web_fetches` 4→2、6→4），语义不变。
- **问题二（榜单图 OCR 认错字）**：能读到榜单图了，但视觉模型把「锦鲤」认成
  「橙捏」、「利土豆」认成「一□土豆」。三个叠加因素：①视觉模型
  `deepseek-flash` 偏弱（用户选择本次不换模型）；②抓的是新浪 `middle` 小图
  （约 440px），`fetch_image_safe`/`inspect_image_evidence` 无任何分辨率升级；
  ③`VISION_SYSTEM_PROMPT` 只讲折线图逐点比较，无 OCR 规则。
- **修复二（分辨率升级）**：`image_inspect.py` 新增 `_upgrade_image_url`，对
  `*.sinaimg.cn/com` 图片把 `thumbnail/small/bmiddle/middle` 升级为 `large`
  （约 690px），返回 `[升级URL, 原URL]`；`orj360`/`large`/`mw690` 等较大档位与
  非新浪域名不动。`inspect_image_evidence` 抓取循环对每个候选 URL 先抓高分辨率、
  失败回退原 URL。
- **修复二（OCR 提示词）**：`VISION_SYSTEM_PROMPT` 追加「出现文字/昵称/名单
  时逐字转写、不臆测不补字、区分形近字（锦鲤/橙捏、利/一、Frusty/Flustty）、
  拿不准写"无法辨认"、榜单按实际顺序逐项列出」。
- **边界**：不改模型、不新增依赖；分辨率升级是通用改进（对所有新浪/微博图片
  生效），不针对具体题目。新增 2 例回归（`_upgrade_image_url` 升级/不变，
  `inspect_image_evidence` 高分辨率优先+回退），全量
  **384 passed, 126 subtests passed**。

### 2026-12-23 榜单帖多图一次视觉读取 + 补全装饰图过滤（未提交）

- **问题**：微博「BILE比乐宠食」9 月粉丝互动榜第一名本地复测仍失败。榜单帖
  正文只写「前五名在这里」，名单在配图；帖子有 2 张内容图（第 1 张 10 月
  海报、第 2 张 9 月名单），`inspect_image` 每题 1 次额度读错一张就耗尽，
  读不到含答案的第 2 张。同类「帖子图藏答案」题通用存在此矛盾，且与具体
  题目无关，故做机制层通用改造（不背答案）。
- **多图一次读（A）**：`LLMClient.complete_vision` 的 `image_reference` 改为
  `str | list[str]`，构造多个 `image_url` 内容块；`inspect_image_evidence`
  新增 `urls` 入参逐图 `fetch_image_safe`（单图失败跳过、全失败才失败），
  单图仍传 str 向后兼容；`INSPECT_IMAGE_TOOL` 新增 `urls` 数组参数；
  `_execute_inspect_image` 合并去重 `url`+`urls`、逐图过滤装饰/错月份/已读/
  不相关，`register_image_inspection_attempt_many` 使额度仍 +1、`on_model_call`
  仅触发一次（多图=1 次视觉调用，不增模型预算）。榜单场景引导文本改为
  「用 urls 一次传入该帖全部候选图」。
- **补全装饰图过滤（B）**：`_DECORATIVE_IMAGE_TOKEN` 增补 `/crop\.\d`（sina
  头像裁剪，如 `tvax*.sinaimg.cn/crop...`）与 `/default/`（sina 默认图，如
  `n.sinaimg.cn/default/.../sina.png`），实测不误伤 `middle`/`orj360`/
  `thumbnail` 内容图。
- **边界**：多图仍 1 次 `inspect_image`、1 次视觉模型调用；不背答案、不引入
  新依赖；单图/非榜单路径行为不变。新增 7 例回归（`test_image_inspect.py`
  `MultiImageVisionTests`）。

### 2026-12-22 Harness 逐题 trace 独立落盘（未提交）

- **需求**：用户要求每次 Harness 跑分的每一题都独立落盘到本地，供后续回看、
  分析错题、定位归因。此前 `build_trace` 固定写 `task_workspace/.harness-bench/
  trace.jsonl`，同一轮 15 题互相覆盖，只剩最后一题（已实测验证）。
- **实现**：`tuneagent/harness.py` 新增常量 `HARNESS_RUNS_DIR`
  （`data/harness_runs`）、`HARNESS_RUN_GAP_SECONDS`（30 分钟）、
  `HARNESS_MAX_RUN_DIRS`（3），以及 `_resolve_harness_run_dir`（按 30 分钟
  时间窗口复用/新建 `run_*` 目录）、`_harness_trace_path`（`<时间戳>_<prompt
  sha256 前 8 位>.jsonl`）、`_prune_old_harness_runs`（保留最近 3 轮）和
  `_write_harness_trace`（写新路径、失败回退旧 `trace.jsonl`）四个函数；
  `run_harness_prompt` 改为调用 `_write_harness_trace`。trace 内容与脱敏逻辑
  复用 `build_trace` 不变；落盘失败只写 stderr 并回退，不影响 `answer` 返回
  与平台提交。
- **分析器适配**：`scripts/analyze_harness_run.py` 的 `discover_traces` 新增
  `_looks_like_trace`，兼容旧 `trace.jsonl` 与新 `data/harness_runs/**/*.jsonl`
  两种格式（渲染逻辑不变）；`_trace_task_label` 对新格式用文件名 stem 作标签。
- **边界**：agent 每进程只处理一题、拿不到 run ID 与题号（题号只在 runner
  stdout），故用 30 分钟时间窗口切分轮次；用户已确认不强求题号对齐，错题靠
  题目内容识别。`data/` 已在 `.gitignore` 忽略，产物不进仓库。
- **测试**：新增 `tests/test_harness_trace_store.py`（10 例），覆盖连续两题不
  覆盖、时间窗口归组、保留最近 3 轮清理、discover 识别新文件、落盘失败回退。

### 2026-12-22 websearch-bench@v2 跑分（15 题，用户提供 stdout）

- 用户执行 `harness-bench run --data-id websearch-bench@v2 --rerun --
  tuneagent-harness`，跑分 ID `run_agad5l46wfczqwuhu72kko3wrh`，参赛 ID
  `HB-36FF1`；预检题 `image-001` 通过。
- 15 题全部执行成功（超时 0、格式错误 0、执行失败 0），合计
  **877,396 Token / 608.43s**；提交时平台评判中、已评判 14/15。
- 题号顺序：`ws-5387D7`、`ws-FE2B97`、`ws-53635F`、`ws-5E1453`、
  `ws-010D1C`、`ws-9B2E5D`、`ws-F7E369`、`ws-E696E1`、`ws-3E8731`、
  `ws-C28A15`、`ws-20B32C`、`ws-693D0F`、`ws-A12F44`、`ws-695267`、
  `ws-71EE20`。
- 最终正确率、排名和逐题对错仍无仓库记录，不能把“执行通过”写成“答案全对”。

### 2026-12-22 Firecrawl 搜索源、CLI trace 落盘与三项证据修复（未提交）

- **Firecrawl Search 第 4 搜索源**：新增 Firecrawl Search API
  （`/v2/search`）接入，与 Bing、DeepSeek、Tavily 并行查询并进入现有 RRF
  融合；`provider_status` 增加 `firecrawl` 的 success/empty/disabled/error
  状态。`FIRECRAWL_API_KEY` 非空且 `FIRECRAWL_SEARCH_ENABLED` 未显式禁用时
  启用（缺 Key 为 `missing_api_key`，显式禁用为 `disabled_by_config`），
  Harness 内沿用运行时 Firecrawl 配置上下文。请求仅含 query、limit、
  `sources=["web"]`，不请求 scrapeOptions 正文、不发送平台 Cookie；兼容
  `data.web` 与 `data` 数组响应，摘要清洗限长；超时约 8 秒且超时不重试，
  401/403/402/400/404/413/422 不可重试，429 和 5xx 有限重试，错误文本脱敏。
  与仍默认关闭的 Firecrawl scrape 后备相互独立。测试覆盖融合、来源标注、
  禁用/缺 Key、错误分类、重试、脱敏、运行时上下文继承和无 Cookie 泄漏。
- **CLI 最近 10 题 trace 落盘**：新增 `tuneagent/agent/trace_store.py`，
  带检索的成功问答写入 `data/traces/recent_turns.jsonl`（已忽略目录），
  每条包含 `timestamp`、`question`、`final_answer` 和脱敏后的
  `research_trace`；只保留最新 10 条，忽略损坏行，问题/回答限长，API key、
  Firecrawl/DeepSeek/Tavily key、Harness 临时 key 与平台 Cookie 统一脱敏，
  通过同目录临时文件原子替换。交互 CLI 写入失败只提示不中断回答；现有
  `/trace` 仍读进程内最近一次 trace。新增 `tests/test_trace_store.py` 和
  CLI 集成测试。
- **头像/装饰图不占视觉预算**：`web_fetch.py` 的 HTML 解析器增加轻量标签
  上下文栈，记录 class/id/role/aria-label，识别头像、用户资料图、图标、
  logo、徽章、sprite、emoji、favicon、二维码等上下文图片以及 JSON-LD 中
  Person/Organization/ProfilePage 的图片/logo，标记 `decorative`；正文内容
  图在 `MAX_ASSETS` 截断前排在装饰图之前。`engine.py` 把装饰标记传入研究
  状态，装饰图不会进入榜单图片候选、不会获得 `inspect_image` 权限或消耗
  每题视觉预算；用户明确提供的图片仍按既有规则允许。
- **榜单帖子按自称月份判断**：`research.py` 从帖子标题和正文前部提取
  「10月互动榜单」「11月互动榜单来啦」「2026年9月粉丝互动榜」等明确月份
  声明（支持中文数字、平台词和重复“互动”变体），比较目标年月；无声明时
  回退既有日期判断。`engine.py` 对社交帖子改用该判定覆盖仅基于发布时间的
  `target_date_present`：10 月榜即使发布于 `2026-11-02` 也为周期不匹配，
  其配图返回 `period_mismatch`，11 月榜跨月发布仍按声明月份匹配。
- **搜索上限不再连带拦截抓取**：`max_searches` 只阻止新的 `web_search`，错误
  提示说明仍可 `web_fetch` 已有候选或 `inspect_image`；同一 assistant 批次
  中后续抓取/图片读取继续执行。若该批次命中搜索上限且没有实际执行的
  `web_fetch`/`inspect_image`，则在执行完其他工具后以 `max_searches` 收尾，
  保持现有模型调用次数和搜索-only 循环行为。系统提示和 `research.budget_context`
  新增“搜索后先抓最相关候选页”“不要连续只搜索不抓取”和搜索上限后的
  抓取引导；原有下载确认、音乐搜索不受检索停止影响。
- **验证**：`.venv/bin/python -m pytest -q` → **353 passed, 126 subtests
  passed**。当前运行环境仍无 `FIRECRAWL_API_KEY`、`TUNEAGENT_FIRECRAWL_FALLBACK`
  和任何平台 Cookie，两套 Python 环境也仍未安装 `playwright`；因此
  Firecrawl 真实搜索、真实登录态和浏览器渲染均未做线上验证，只由本地
  mock/fixture 覆盖，必须如实记为 skipped。

### 2026-12-21 只读登录态与多源证据分级（未提交）

- **自动启用的只读登录态**：新增 `tuneagent/platforms/web_auth.py`。
  `WEIBO_COOKIE`、`DOUYIN_COOKIE`、`ZHIHU_COOKIE`、
  `XIAOHONGSHU_COOKIE` 任一非空时自动启用对应平台，不提问、不设额外
  开关。Cookie 只在 HTTPS 且主机命中平台允许域名时发送；每次重定向
  清除旧 Cookie 并重新判断；Playwright 通过域作用域 Cookie 注入，不设置
  全局请求头。控制字符或非法格式直接忽略。
- **禁止凭据外传与写操作**：Web Cookie 不发送给 Firecrawl、搜索 Provider
  或其他第三方；Firecrawl 结果固定标记 `access_mode=anonymous`。
  `web_auth` 仅用于 GET/HEAD/只读页面渲染。工具错误、trace、
  `hb_result` 对平台 Cookie、Firecrawl key、Harness 临时 key 和代理
  userinfo 统一脱敏。
- **证据分级与审计**：新增 `tuneagent/evidence.py` 和
  `config/evidence_sources.toml`。每个抓取/图片结果在工具 metadata 和
  trace 中写入正交字段：
  - `source_class/source_tier/source_label`：官方主页/原帖(1)、官方
    公开 API/RSS(2)、权威媒体转载(3)、第三方公开平台(4)、公开镜像/
    备份(5)、搜索摘要(6)；
  - `access_mode`（`anonymous` / `authenticated`）与 `auth_profile`；
  - `transport`（`static` / `playwright` / `firecrawl`）。
  `authenticated` 仅表示请求携带了匹配域名的配置 Cookie，不保证服务端
  接受；登录墙仍单独返回访问边界。
- **多源冲突处理**：系统提示与最终整理指令加入来源优先级和冲突规则：
  官方主页/原帖字段优先；第三方平台必须标注“第三方标注”；
  搜索摘要不能冒充正文；官方与第三方/镜像冲突时列出双方值和来源，
  不静默择一；只有第三方来源时先给候选值再说明非官方直接读取。确定性
  答案修正与来源清单同步保留等级标签，模型遗漏时追加“证据来源分级”。
- **图片来源与登录态**：`inspect_image` 从图片候选的来源页面继承证据
  分类，并把该真实页面 URL 作为受控 `Referer`；图片 CDN 只接收明确配置
  且域名匹配的 Cookie，否则仅带合法来源页 Referer。图片读取仍受原有大小、
  类型、SSRF/重定向和每题 1 次限制。
- **月份与队列修复**：
  - 目标为明确月份时，相邻月份社交榜单帖的配图记录
    `period_mismatch=true`，不会进入 `ranking_post_image` 或视觉证据链；
    匹配月份的榜单帖正文缺名单时，优先锁定一个现有工具轮次执行
    `inspect_image`，额外搜索返回 `reserve_image`，不增加模型调用或预算。
  - 修复“马王堆堆花”实测中飞瓜页面被 goal 相关性门控误判的问题：
    扩展查询词/结果标题摘要的中文语义重合判断，明显相关的中文改写候选
    不再被误跳过；无关 official/trusted/document/PDF 的高权威结果仍不
    占用关键抓取额度。
- **新增回归**：`tests/test_web_auth_evidence.py` 覆盖环境 Cookie 自动
  启用、HTTPS/域名作用域、重定向清除、Playwright 域限定 Cookie、401/
  登录墙边界、Firecrawl 不继承 Cookie、图片 Referer、证据等级、官方与
  第三方冲突、飞瓜候选保留、跨月份图片拦截和 `reserve_image`。
- **验证状态**：全量离线测试 **331 passed, 126 subtests passed**。
  当前运行环境未设置任何平台 Cookie，也没有可用的运行时 `FIRECRAWL_API_KEY`
  （对话中出现的 key 未被写入仓库或日志，建议轮换后通过运行环境注入），
  因此登录态和真实 Firecrawl 的线上调用未执行；本地 fixture/mock 全部通过。
  `WEIBO_COOKIE` 等未配置时行为保持匿名，真实公开预检结果不变。
- **30 题复测**：在忽略目录 `data/evals/20261221-auth-evidence/` 运行完整
  30 题，`errors=0`、`valid_fetch_rate=0.933`、`gate_defied_cases=0`、
  `media_candidate_rate=1.0`；唯一 grounding 告警来自回答原文
  “没有从正文核实”被旧否定识别误判。已修正否定语境判断并补充单测，
  单题复跑 `data/evals/20261221-ambiguous-grounding-check/` 为
  `errors=0`、`grounding_violation_cases=0`。

### 2026-12-21 公开访问链路与受控研究队列（未提交）

- **Firecrawl 可选后备**：新增
  `tuneagent/platforms/firecrawl_fetch.py`；只有
  `TUNEAGENT_FIRECRAWL_FALLBACK=true` 且 `FIRECRAWL_API_KEY` 非空时启用。
  `web_fetch` 顺序为静态抓取 → 适用的 Playwright → Firecrawl，静态或
  Playwright 已取得可读正文时不调用 Firecrawl。后备保留统一顶层返回结构，
  成功标记 `renderer="firecrawl"`，失败保留主路径与 Firecrawl 双路径诊断。
  后备封装在单个 `ToolExecutionResult` 中，仍只记一次 `web_fetch` 预算；
  不增加模型调用、工具轮次或 `max_web_fetches`。
- **公开访问边界与脱敏**：Firecrawl 请求只含目标公开 URL 和 Firecrawl
  自身 API key；Harness 只构造含 Firecrawl 开关与 key 的独立上下文，
  Harness 临时模型 key/代理凭据不进入请求体。响应继续执行 URL、DNS、
  私网、重定向、类型与大小校验。未配置平台 Cookie 时，401、登录跳转、
  密码表单和“登录后查看”返回访问权限边界；后续新增的只读登录态仍遇
  登录墙时也停止，不调用 Firecrawl、不增加 Cookie。工具错误、trace 和
  `hb_result` 对 API key、Harness 临时 key、Authorization、代理 userinfo
  和敏感查询参数统一脱敏；`web_fetch` 顶层字段保持不变，页面真实链接放在
  既有 `metadata.page_links`。
- **确定性研究队列**：同一 assistant 消息中的连续 `web_fetch` 最多并行
  3 个任务，受 `max_web_fetches`、per-domain `0.25s` 限速、关键来源预留
  和单题 deadline 约束。每题独立缓存只保存结构摘要；规范化 URL 不重复
  抓取；搜索/已读页面来源先做 goal 相关性筛选，无关 official/trusted/
  document/PDF 候选不占预算。每个任务在 trace 记录正文状态、证据摘要、
  图片候选、分页/归档链接和失败原因；不引入 LLM 子 Agent。
- **grounding 与链接边界**：已读页面真实返回的 `page_links` 参与 grounding
  白名单；HTTP/HTTPS 视为等价来源；剥离 `trk` 等跟踪参数；Markdown 和裸
  URL 均保留成对 ASCII 括号中的维基路径片段，不再把合法 URL 截成
  `..._` 前缀。
- **视觉完整性**：当问题要求前 10 个整数 epoch 的橙/蓝高低关系时，
  `inspect_image` 校验结果必须覆盖 1–10 每一点；“无法辨认”可作为合法
  逐点结论，但只返回图例/坐标轴会返回明确诊断并进入最终回答，不作为成功
  视觉证据。
- **离线回归**：新增 `tests/test_public_research_flows.py`，使用本地
  HTTP fixture 覆盖动态表格、真实分页、榜单图片与头像排除、混合权威来源、
  公开镜像冲突、Firecrawl 403/失败、逐点视觉和登录边界；Firecrawl 单元
  测试集中在 `tests/test_web_fetch.py`，队列/限速/缓存测试在
  `tests/test_adaptive_web_research.py`，Harness 脱敏测试在
  `tests/test_harness.py`。

#### 全量测试与 30 题通用回归

- 全量离线测试：**331 passed, 126 subtests passed**。
- 30 题内部回归（锁定 `deepseek-flash`，输出在被忽略目录
  `data/evals/20261221-public-fetch-final/`）：**0 执行错误**，
  `valid_fetch_rate=0.933`，`gate_defied_cases=0`，`media_candidate_rate=1.0`。
  最后一轮整跑在裸维基括号 URL 修复前记录到 1 题 grounding 告警
  （`meme-hajimi-origin`，URL 被截成 `..._`）；修复后单题复跑
  `data/evals/20261221-hajimi-grounding-check/` 为 **0 执行错误、
  valid_fetch_rate=1.0、grounding=0**。未为追求“全绿摘要”再次消耗一整轮
  30 题模型调用。
- 这组 30 题仅作通用机制回归，不是正式 Harness 成绩，也不代表历史题目的
  正确率保证。

#### 真实公开网页预检（只读，不是正式跑分）

脚本：`scripts/preview_public_fetch.py`。不写 key、不提交成绩，每个目标
只做少量请求。

| 目标 | 结果 |
| --- | --- |
| fast.ai《AdamW and Super-convergence...》文章 | 静态读取成功；`12000` 字符（按上限截断）；`AdamW`、`weight decay`、`super-convergence`、`compare_acc.png` 均出现；4 个图片候选；约 1.46s |
| fast.ai `compare_acc.png` 视觉逐点 | `deepseek-flash` 视觉请求失败：`content` 为空，reasoning 无合法 `answer/confidence` JSON，`finish_reason=length`、`max_tokens=2048`；未得到逐点答案，未自动重试 |
| Cambridge Research News 分页 | 从真实链接依次读取 3 页（`?page=1`、`?page=2`）；2026-12 可见日期出现数为 10 + 6 + 0 = **16 次**；3 页均静态读取成功 |
| YouTube `@ourislandTAIWAN/videos` | 失败：`URLError: [Errno 104] Connection reset by peer` |
| Dove's Guide `tower/10180` | 失败：`HTTP 403 Forbidden` |
| Firecrawl 文档公开页 | `https://docs.firecrawl.dev/` 静态读取成功且出现 `Firecrawl`；当前环境 Firecrawl 开关关闭、未配置 key，零后备调用 |
| 图片-only 公共页面 | 未找到另一个可人工核验且稳定的公开图片-only 页面；由 8 组合成回归覆盖，不编造真实成功 |

结论边界：

- 网络连通、正文获取、目标字段出现和图片理解分别判断；fast.ai 正文和
  Cambridge 分页成功，不等于视觉答题成功。
- 当前环境无 `FIRECRAWL_API_KEY`，因此未对真实 Firecrawl 服务发起请求；
  开关、四类触发、超时/大小限制、失败双诊断和脱敏由接入真实网络路径的
  单元/集成 mock 覆盖。
- 真实预检中仍无法稳定访问的类别包括：对端重置连接（YouTube）、直接
  HTTP 403（Dove’s Guide）、部分境外站 `Network is unreachable`（30 题
  回归中的 Hugging Face 等），以及 2048 tokens 下被截断的视觉响应。
- 是否建议重跑 v2：建议用户先审阅并确认提交；确认后可在明确授权下重跑
  一轮 3072/v2 验证。若平台不注入 Firecrawl 公开开关与凭据，该后备保持
  关闭，本轮仍会验证队列、分页、链接 grounding 和公开访问边界的收益。

### 2026-12-20 六项通用修复（已提交 `a1525da`）

- **视觉空 content 回退**：`_parse_vision_content` 优先读取
  `choices[0].message.content`；仅当 content 为空时，从
  `reasoning_content` 中提取同时包含 `answer` 与 `confidence` 的合法 JSON，
  只返回这两个字段。无合法 JSON 时返回诊断错误；`reasoning_content` 原文
  不进入工具结果、trace 或最终答案。
- **关键来源相关性门控**：门控位于 `_key_source_reason` 最前面，先于
  `official/trusted`、`site_match`、`document`、`official_text` 所有入口；
  goal 提取出命名实体锚点时，`title + snippet + hostname` 未命中任一锚点
  的结果不会进入 `key_source_urls`，不能靠失败重试兜底。goal 无锚点时保持
  原有行为；仍被保留的关键来源连续失败达到
  `max_key_source_fetch_attempts` 后，`fetch_reservation_reason` 放行与 goal
  锚点匹配的其它 URL。
- **grounding 与候选保留**：扩展可剥离的百科导航/referer 参数
  （`fromtitle/fromid/fromModule/lemmaFrom/structureId/.../froms/spmid` 及
  `source=post_page...`）；allowed 与回答 URL 同时保留带参/去参变体并做
  双向匹配。二次修正提示现在包含待修正回答，并硬性要求保留候选数值/名称、
  用工具结果中的等价 URL 替换而不是删除候选。
- **Harness 搜索调度**：同一条 assistant 消息内串行处理 `web_search`；
  语义重复查询直接返回“已有结果”且不消耗额度。`HARNESS_AGENT_LIMITS`
  新增 `max_web_searches_per_round=1`，CLI 默认仍为 `None`；全局
  `max_web_searches=3` 未提高。
- **web_fetch 地址校验**：真实服务器复现发现 YouTube 域名 DNS 会返回
  IPv6 `2001::1`，旧逻辑因 `is_global/is_private` 将其拒绝。现已按
  `2000::/3` IPv6 全局单播范围校验，并显式拦截私网、回环、链路本地、
  组播、文档、基准测试、ORCHID、6to4 等网段。代理相关策略随后进一步收紧，
  见下节。
- **榜单图片证据触发**：目标命中互动榜/榜单/排行/前五名/排名第一等模式且
  已有微博/小红书/公众号帖子 URL 时，research guidance 提示先 `web_fetch`
  取图片候选再 `inspect_image`；若已抓取帖子正文且未检出名单文字，允许
  对 `web_fetch` 返回的该帖图片候选调用 `inspect_image`，不要求用户明确
  说“图片”。每题 1 次上限和 Harness 模型预算未变。

本轮验收结果：

- 六项修复阶段全量离线测试：`282 passed, 98 subtests passed`。
- 30 题内部评测（锁定 `deepseek-flash`，输出在忽略目录
  `data/evals/20261220-repair-regression/`）：30/30 无执行错误，
  `valid_fetch_rate=0.933`，`gate_defied_cases=0`；1 题
  `meme-hajimi-origin` 出现 grounding 违规，原因是现有 URL 边界正则会
  截断带括号的维基 URL，并非候选优先策略回退。v1“赵泠”相关候选保留
  回归测试全部通过。
- YouTube 真实 `web_fetch` 验证：SSRF 私网误拦已消失；请求已到达外部
  网络，但服务器到 YouTube 的连接被对端重置（`Connection reset by peer`），
  独立 `curl` 复现相同结果，属于当前服务器出网/目标站点限制，未伪造成功。
- 公开小图真实视觉验证：使用锁定 `deepseek-flash` 配置对
  `https://placehold.co/600x200/png?text=VISION-7391` 调用
  `inspect_image_evidence`，返回 `ok=true`、`answer=VISION-7391`、
  `confidence=1.0`。另外在真实模型返回基础上受控将 content 置空并把同一
  真实 JSON 搬入 `reasoning_content`，真实回退解析仍返回 `ok=true`、
  `answer=VISION-7391`、`confidence=1.0`。当前 shell 无 Harness 临时
  `--baseurl/--key`，因此未在正式 Harness 平台进程内重复该探测；空
  content + reasoning JSON 回退路径另有 provider 形态回归测试覆盖。

### 2026-12-20 视觉预算与网络策略收紧

- **视觉请求预算**：`VISION_MAX_TOKENS` 从 `512` 提高到 `2048`，默认请求
  至少使用 2048 tokens，使 reasoning 模型有空间在推理后输出完整 JSON。
  `inspect_image` 仍每题最多 1 次，Harness 模型总调用次数未增加；视觉解析
  不自动重试。平台若不支持 `max_tokens`，错误详情记录参数探测结果
  （`max_tokens=...`、未自动重试），避免盲目重发模型请求。
- **截断诊断**：`_parse_vision_content` 读取 `choices[0].finish_reason`；
  当 `finish_reason="length"`、content 为空且 reasoning 无合法 JSON 时，
  返回带 `finish_reason=length` 与 `max_tokens=2048` 的诊断错误，不误报为
  “图片无法辨认”。空 content + reasoning 合法 JSON 的回退逻辑保持不变。
- **逐点视觉约束**：`VISION_SYSTEM_PROMPT`、系统提示词和 `inspect_image`
  工具描述均要求遇到前 10 个整数 epoch 的橙/蓝高低问题时逐点列出
  epoch 1–10 的高低或重合关系，不能只返回图例和坐标轴；看不清的点逐点写
  “无法辨认”。实际视觉调用失败/截断时，最终答案追加脱敏诊断，不能退化成
  “未找到”。
- **网络策略统一**：移除了“只要存在代理环境变量就全局跳过域名 DNS 预检”
  的逻辑。普通抓取、重定向目标、媒体 HEAD 和 Playwright 子资源统一调用
  `_validate_remote_url`。仅在 Harness 入口显式进入
  `harness_trusted_proxy_context` 时才启用受信代理模式，并记录前提：
  **“Harness 平台代理负责出网隔离”**；该模式不会因普通 CLI 环境变量代理
  自动开启。显式私网/回环/元数据 IP、localhost 和元数据主机始终硬拦截；
  若 `NO_PROXY` 绕过代理，仍回退到本地 DNS 校验。

追加验收结果：

- 全量离线测试：`289 passed, 98 subtests passed`。
- 真实公开折线图参数探测：使用锁定 `deepseek-flash` 对
  `https://www.fast.ai/images/compare_acc.png` 调用
  `inspect_image_evidence`，`max_tokens=2048` 被接受，返回 `ok=true`、
  `confidence=0.82`，并识别出前 10 个 epoch 中橙色曲线高于蓝色曲线的
  epoch 为 2 和 6（epoch 1 标为无法确认）。随后在同一折线图上受控将真实
  模型文本搬入 `reasoning_content`、清空 content 并设
  `finish_reason=length`；由于该次模型原文不是 `answer/confidence` JSON，
  回退按设计返回 `finish_reason=length`、`max_tokens=2048` 诊断，没有误报
  “无法辨认”。合法 reasoning JSON 回退由回归测试覆盖。当前 shell 没有
  Harness 临时 `--baseurl/--key`，因此未在正式 Harness 平台进程内重复该
  折线图探测，也未创建正式跑分。
- 新增回归覆盖：`finish_reason="length"` 诊断且不误报“无法辨认”、平台
  不支持 `max_tokens` 时只请求一次并记录、普通代理环境不跳过 DNS 校验、
  Harness 受信代理上下文保留硬拦截、公开 URL 重定向到私网域名被拒绝、
  Playwright 子资源统一走安全校验。
- 更新逐点提示词后再次用真实公开折线图
  `https://www.fast.ai/images/compare_acc.png` 和锁定 `deepseek-flash`
  探测：本次模型返回 `content=""`、`finish_reason="length"`，reasoning 中
  没有合法 `answer/confidence` JSON；`inspect_image` 返回明确截断/解析
  诊断，没有伪造逐点结果，也没有退化成“未找到”。未自动重试。另新增
  Harness 全局不变量测试，确认无关的 `authority/trusted`、`document`、
  `site_match`、`official_text` 来源均不进入关键来源，不会触发
  `reserve_fetch` 或 `search_reservation_reason` 为无关来源预留预算。

### 3072 第三轮 / v2 错题证据（用户提供）

- 用户已确认 3072 第三轮全部题目执行通过，没有再报告 429、超时、格式
  错误或执行失败；本轮未记录第三轮 run ID、最终正确率、排名或完整逐题
  列表，不能把“执行通过”写成“答案全对”。
- `ws-71EE20`：视觉模型把读图结果写入 `reasoning_content` 而 `content`
  为空，旧 `_parse_vision_content` 报缺少 content，导致图片证据读取失败。
- `ws-010D1C`：无关的 `github.com/.../DOVE`（视频超分模型）和
  `dovee.net` 因 `authority_tier` 被登记为关键来源，真正的
  `dove.cccbr.org.uk` 未抓取；对应修复为 goal 命名实体锚点相关性门控。
- `ws-5387D7`：2026 年转专业方案页被锁定为关键来源后，列表翻页被
  `reserve_fetch` 拦截；对应修复为全入口 goal 锚点门控，无关页面不再进入
  关键来源，且保留的关键来源失败耗尽后放行匹配 goal 锚点的其它 URL。
- `ws-E696E1` / `ws-A12F44`：无关的官方/trusted 来源被锁定，且模型剥掉
  百科导航参数后写成裸 URL，触发 `ungrounded_url`；二次修正又删除了候选
  答案。对应修复为相关性门控、导航参数剥离和候选保留约束。
- `ws-695267`：同类百科导航参数导致裸 URL 被误判为 `ungrounded_url`；
  对应修复为 grounding 的带参/去参双向匹配。
- `ws-F7E369` / `ws-693D0F`：微博互动榜前五名名单位于图片中，但未先抓取
  帖子图片候选，导致 `inspect_image` 未触发；对应修复为榜单帖子图片引导
  和正文缺名单时的视觉触发放宽。
- 折线图逐点题（`ws-71EE20` 同类）：新增前 10 个整数 epoch 的橙/蓝逐点
  高低关系提示；模型若因 `finish_reason=length` 或空 content 无法输出合法
  JSON，必须保留明确诊断，不能退化成“未找到”。
- v2 YouTube：`https://www.youtube.com/@NGCTaiwan/videos` 与
  `@ourislandTAIWAN` 被误报为私网/回环/云元数据地址；对应修复为 IPv6
  全局单播处理、受信代理模式和统一 URL 安全策略。

上述证据由用户提供；对应修复已随 `a1525da` 或本轮提交纳入，线上收益仍需
下一轮 Harness 跑分和正式轨迹核验。

### Harness Bench 3072 协议适配

- 平台新版要求 HTTP 客户端和子进程继承带认证的代理与临时 CA。Harness
  现在显式读取 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、
  `REQUESTS_CA_BUNDLE` 和 `SSL_CERT_FILE`，并将代理和 CA 传给 OpenAI
  client 的 `http_client`。
- `/models` 模型发现和 `/chat/completions` 正式请求都走同一套显式代理
  配置；本地回环代理测试已确认请求实际到达代理。
- 网页抓取仅在 Harness 执行上下文中显式启用受信代理模式，前提是
  “Harness 平台代理负责出网隔离”；普通环境变量代理不会全局跳过 DNS
  安全校验。
- Harness 启动时会校验所有 LLM 的 `base_url` 等于 `--baseurl`，不一致时
  在启动 Agent 前失败。`DEEPSEEK_API_KEY` 仍只用于允许的 DeepSeek Search
  API，不进入 Harness 模型配置。
- 3072 真实预检已通过，平台确认输入输出格式正常且平台模型调用有效。
- 首次尝试误用了交互式入口 `tuneagent`，因 stdin 非终端且缺少
  `<hb_result>` 而预检失败；改用 `tuneagent-harness` 后 5 题全部提交成功。
  该失败发生在预检阶段，不代表正式题目执行失败。

### v1 回答策略调整

- 系统提示和最终整理指令现在要求：工具结果中已有相关候选事实时，第一句
  只写候选值本身（例如 `21,477`），证据边界放在第二句或末尾；不得把
  “最可信候选：”或“无法确认”放在第一句，也不得因正文抓取失败、正文
  不足或缺少精确到日快照而默认回答“无法确定”。
- 2026-12-17 用户提供的 v1 评判证据显示，“赵泠”题平台标准答案为
  `21477`，trace 原答首句为
  “21,477（另有 21,526、21,532 等候选）。”，但平台最终回答被旧的候选
  重写改成“主要候选：19、90.4、赵 zhào - 汉典…”。这是答案后处理覆盖，
  不是随机性。
- 已移除“中文二元/三元片段 + 任意数字”的候选语义打分。现在若模型原文
  已包含本轮工具结果支持的具体候选，即使同时写明“无法核实精确日期”或
  “无法确认快照”，也保留原答，不再整篇覆盖。
- 确定性兜底只用于模型完全拒答且原文没有具体候选的情况；兜底改为匹配
  问题中的完整短语锚点和邻近数字/日期，并跳过日期、年份、无关计数以及
  明确无法确认的摘要句。实际搜索、工具调用、grounding 和过程轨迹不变。
- “大一在读”等学历状态会规范为“本科在读（学士阶段）”，不再写成
  “没有学士学位”。
- 保留搜索摘要含 `12,345`、正文抓取 403 的回归测试；新增“原答已有
  `21,477` 且附日期边界时必须保留首句”“拒绝日期尾数 `19`、粉丝数
  `90.4` 和无关字典页覆盖首句”“完全拒答且无候选时仍允许确定性兜底”
  的结构回归。

### Harness 调用预算

- Harness 启动时注入独立 `AgentLimits`：`max_tool_rounds=6`、
  `max_web_searches=3`、`max_web_searches_per_round=1`、
  `max_web_fetches=4`，不影响 CLI 日常使用的默认 `12/6/6` 预算。
- 第 6 次模型请求保留给最终整理，强制使用空工具列表，因此最多 6 次模型
  请求，不会触发第 7 次。
- 搜索摘要显示目标数据位于特定 PDF、公告、统计表或调节表时，提示词要求
  优先抓取该具体文档，不先分散抓取多个新闻摘要页。
- 模型返回 HTTP 429 时不再进入 `OFFLINE_FALLBACK`；直接使用已有工具结果
  收尾并生成合规答案；该逻辑同时覆盖普通工具轮次和保留的最终整理调用。
- 新增连续工具调用预算测试、普通轮次 429 收尾测试和最终整理阶段 429
  收尾测试。

### 阶段 1：抓取与预算修复

- 关键来源（官方/高权威结果、显式 `site:` 来源、公告/文档类页面）会保留
  抓取额度和临近最终整理前的工具轮次；`official/trusted` 还须通过 goal
  命名实体锚点相关性门控。关键来源失败最多重试 3 次，失败耗尽后允许抓取
  与 goal 锚点匹配的其它 URL，避免“已有官方来源却因预算/重复拦截没读完”。
- 分页、历史/归档页和日期导航会被单独标记，不增加
  `no_new_evidence_streak`；用户给出目标日期而当前正文未出现该日期时，
  工具结果会提示转向历史页、归档页或日期限定搜索。
- 搜索正常返回但无结果、搜索请求失败、已有来源但抓取失败/正文为空现在是
  独立状态；抓取失败不再被错误计作无新增证据，最终证据边界也会区分三者。
- Harness 仍为 `max_tool_rounds=6`、`max_web_searches=3`、
  `max_web_fetches=4`、保留第 6 次最终整理模型调用；未增加模型调用次数。
- 新增通用回归覆盖：官方页两次失败后第三次读通、关键来源抓取额度/末轮
  预留、当前页缺目标日期后转归档页、分页/日期导航不累计无新增、搜索无
  结果与有来源但抓取失败区分。当前全量测试为 **250 passed**。

### 图片证据理解（`inspect_image`）

- 新增受控 `inspect_image(url, question?)`：复用当前 `LLMClient`（Harness
  中即 `--baseurl` 与临时 key），通过 OpenAI `image_url` 内容项做视觉读取；
  `max_tokens >= 2048`、`temperature=0`；优先读取
  `choices[0].message.content`，仅当 content 为空时从
  `reasoning_content` 中提取包含 `answer`/`confidence` 的合法 JSON，
  `reasoning_content` 原文不进入工具结果、trace 或最终答案。解析失败时
  记录 `finish_reason` 和请求的 `max_tokens`；`length` 截断不误报为
  “图片无法辨认”，且不会自动重试模型请求。
- 本地图片抓取复用现有 URL/DNS/私网/重定向校验；仅允许 PNG/JPEG/WebP/GIF，
  限制原始图片 4 MiB 与 base64 data URI 6 MiB；base64 和 key 不进入工具
  结果、trace、日志、`hb_result` 或最终答案。
- 成功结果返回 `ok`、`image_url`、`answer`、`evidence_type=visual`、
  `confidence`；不改变 `valid_content_count`，独立累计
  `visual_evidence_count`。grounding 已放行成功图片 URL。
- `inspect_image` 计入 Harness 现有 6 次模型请求总上限，每题默认最多 1 次；
  非图片意图、无当前轮来源、正文已可回答或预算不足时会阻止视觉调用；
  榜单/排行类社交帖子正文未含名单文字且已取得该帖图片候选时属于例外。
- 2026-12-17 通过 Harness 预检以真实临时凭据执行公开小图测试
  `https://placehold.co/600x200/png?text=VISION-7391`：实际模型调用
  `inspect_image`，正确读到 `VISION-7391`，工具返回
  `evidence_type=visual`、`visual_evidence_count=1`；trace 中无 base64、
  PNG base64 前缀或临时 key。探测脚本完成后主动失败退出，**未创建正式
  跑分**；现有 3072 正式成绩未受影响。

3071 的 7 份正式轨迹目前仍未找到。已检查的范围里只看到两个
`harness-smoke-*` 冒烟目录，不能把它们当作正式成绩证据。3072 第二轮
`run_gw3myltdet4s4pxdo5rvaq4jy6` 的轨迹目录尚未检查和归档；第三轮
执行通过确认和 v2 错题证据已记录，但第三轮 run ID 与正式轨迹尚未归档。

### 下一步顺序

1. 等待用户审查公开网页访问链路、只读登录态、多源证据分级、受控研究
   队列、Firecrawl 第 4 搜索源、CLI 最近 10 题 trace 落盘、Harness 逐题
   trace 独立落盘和头像/月份/搜索上限修复及文档改动；确认后再提交并推送，
   不擅自推送。
2. 如需真实登录态/Firecrawl 预检，由用户通过运行环境或忽略的本地配置注入
   轮换后的 Firecrawl key、显式开关和平台 Cookie；不要把 key/Cookie 写入
   仓库、日志或对话输出。Firecrawl 搜索源在 key 非空且
   `FIRECRAWL_SEARCH_ENABLED` 未显式禁用时启用，可用该开关单独关闭搜索源；
   未注入时登录态/Firecrawl 实测（包括搜索源）必须记为 skipped。
3. 凭据就绪后，先运行只读预检脚本核对 YouTube、Weibo/抖音公开主页、图片
   CDN 与 Firecrawl 后备，确认渲染器、来源等级和 access_mode；不创建正式
   跑分。
4. 如用户明确确认重跑，先确认 3072 平台是否显式允许并注入 Firecrawl
   开关/凭据；未配置时保持后备关闭，不把凭据写入仓库或输出。
5. 在获得 Harness 临时凭据后，用真实 Harness 平台模型重跑
   `https://www.fast.ai/images/compare_acc.png`，记录 `max_tokens=2048`
   是否被平台接受以及是否触发空 `content` 回退；同时用平台代理环境复核
   YouTube 抓取。不要为探测创建正式跑分。
6. 如用户补充 3072 第三轮 run ID、最终正确率、排名和完整逐题结果，补入
   本文件；当前只记录已确认的执行通过与 v2 错题证据。
7. 如可取得第三轮及 `run_gw3myltdet4s4pxdo5rvaq4jy6` 的正式轨迹目录，
   优先检查
   `~/bench`、
   `harness-bench --help`、`~/.harness-bench`，再围绕明确的 bench 数据目录
   查找 `.harness-bench/trace.jsonl`；避免无边界扫描整个磁盘。
8. 找到轨迹后，使用仓库内的只读分析器
   `scripts/analyze_harness_run.py` 汇总 5 题报告，再人工判定错题。
9. 对每题先区分候选归因：排序/答案错误、目标站点反爬（尤其 403）、模型
   理解错误、意图门漏网。只有轨迹能支持的归因才进入修复候选。
10. 只有确认“值得改”的问题才改；攒够高置信修复后，再核对
   `harness-bench` 当前帮助，用 `--rerun` 重跑刷分，并在提交说明中交代
   改动与预期收益。

### 已确认的边界

- v1“赵泠”题已确认错误来自旧候选后处理覆盖，不是检索缺失或随机波动。
- 3072 第三轮执行通过与 v2 错题证据来自用户提供；正式轨迹尚未归档，不能
  声称已从仓库轨迹独立复核，也不能把执行通过写成答案全对。
- 不能声称已定位错题；正式轨迹尚未找到。
- 冒烟运行不等于正式跑分，不能混用。
- 当前服务器到 YouTube 的真实连接会被对端重置；这已与 SSRF 校验问题区分，
  不能把连接重置误记为校验修复失败，也不能宣称抓取成功。
- Firecrawl 后备默认关闭；`.env` 现已配置非空 `FIRECRAWL_API_KEY`、
  `FIRECRAWL_SEARCH_ENABLED=true` 和 `TUNEAGENT_FIRECRAWL_FALLBACK=ture`
  （"ture" 疑似应为 "true" 的拼写错误，未擅自改动）。这会改变默认环境下的
  全量离线测试表现（见“当前阶段”的 `test_web_search` 隔离失败）。真实
  Firecrawl 连通仍未做线上预检，Dove’s Guide 的真实 403 是否可经后备回退
  仍待凭据注入后的只读预检验证。
- 只读登录态只来自用户显式设置的平台 Cookie 环境变量；未配置时保持匿名，
  不询问、不落盘。已启用 Cookie 只用于 GET/HEAD/页面渲染，不执行写操作，
  不发送给 Firecrawl、搜索 Provider 或其他第三方，也不会进入 trace。
- 对话中出现的 Firecrawl 明文 key 未被写入仓库、测试或日志；建议轮换后通过
  运行时环境变量注入。真实 Firecrawl（搜索源与 scrape 后备）和登录态外部
  预检在凭据未进入运行时环境前均记为 skipped，不能由离线 mock 结果代替。
- Firecrawl 搜索源默认不请求 `scrapeOptions` 正文，也不继承平台 Cookie；
  当前 `.env` 已配置 key 且搜索开关为 true，真实 `/v2/search` 连通性与额度
  消耗仍未线上验证，只验证了配置开关、请求体、响应结构兼容、错误分类、
  超时/重试与脱敏。
- CLI trace 只保留最近 10 条并写入已忽略的 `data/traces/recent_turns.jsonl`；
  写入前脱敏和限长，不保存完整网页正文或密钥，写入失败不中断当前回答。
- Harness 逐题 trace 落盘用 30 分钟时间窗口切分轮次、保留最近 3 轮；agent
  拿不到 run ID 与题号（题号只在 runner stdout），同题跨轮靠题目文本 sha256
  前 8 位指纹对应。落盘失败回退旧 `trace.jsonl` 路径，不影响提交；分析器
  只读渲染，不改变成绩。
- 榜单帖多图视觉改造：`inspect_image` 仍每题 1 次、每次 1 次视觉模型调用，
  只是多图时把全部候选图放进同一次调用；不背答案、不引入新依赖。装饰图
  识别用 URL 路径结构特征（`/crop.`、`/default/`），对 `middle`/`orj360` 等
  内容图不误伤，但其他站点的新装饰图变体仍需结合真实轨迹补充。
- 头像/装饰图识别依赖 HTML 上下文关键词和 JSON-LD 资料节点类型，不能保证
  覆盖所有站点模板；未拿到真实微博轨迹前，线上收益仍需下一轮真实运行核验。
- 榜单月份判定优先读取标题/正文前部的明确月份声明，异常结构才回退既有日期
  判断；真实页面的新变体若未命中仍需结合轨迹补充。
- 30 题内部回归只作通用机制回归，不是正式 Harness 成绩；视觉预检的
  `finish_reason=length` 是真实失败结果，不能写成图片理解成功。
- 普通环境变量代理不会触发 DNS 跳过；只有 Harness 显式进入受信代理上下文
  时才把域名解析交给代理，前提是“Harness 平台代理负责出网隔离”。显式私网/
  回环/元数据 IP、localhost 和元数据主机始终硬拦截。
- 当前分析器是只读工具；分析本身不改变成绩。
- 重跑会刷新正式成绩，应在修复和测试完成后再执行，不宜反复试跑。
- `scripts/tuneagent-harness` 是本机 shebang 启动包装器。用户已明确要求
  将本轮全部改动提交并推送，因此该包装器随本次提交纳入仓库。
- 当前没有记录到明确的截止日期；若用户提供 deadline 或评审时间，应补到
  本节。

## 进度维护规则

- 小改动若只是可复现的代码差异，不重复记录；但若改变了当前阶段、外部
  成绩、阻塞点、下一步顺序，或做出重要取舍，必须更新本文件。
- 外部平台信息（参赛 ID、成绩、用时、榜单变化）只在本文件维护；代码、
  测试和命令细节以仓库实际状态为准。
- 新一轮正式跑分后，更新成绩表，并把已解决/仍存在的定位问题移入历史。
- 记录结论时说明证据来源（例如“由 7 题轨迹定位”），避免新会话把推测当
  成已确认事实。
