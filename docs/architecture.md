# TuneAgent Architecture

本文描述当前**实际运行**的 Python 架构，以及它与早期 Cordis / TypeScript 骨架的关系。

## 1. 设计目标

TuneAgent 当前要解决三类任务：

1. **通用检索任务（主线）**：用户用自然语言提出公开网页/媒体信息查询，Agent 通过
   多源搜索、正文抓取、图片证据读取、来源分级和 grounding 给出带来源回答，并适配
   Harness Bench 单题 headless 与 180 秒硬时限。
2. **交互式音乐任务（领域模块）**：支持网易云音乐搜索、清洗、权限检测和受控下载，
   保留课程“数据爬虫与清洗”主题的完整垂直场景。
3. **无人值守任务**：每 30 分钟抓取一次网易云新歌榜，持久化原始数据和清洗结果，
   比较相邻批次的榜位变化。

设计上尽量保持“展示层”和“核心逻辑”分离：`tuneagent/agent` 不依赖 Rich
或 prompt_toolkit；CLI 只是消费 `AgentEvent` 的一个展示外壳。核心检索能力通过
通用工具、按需加载的 playbook/site guide 和通用失败回退实现，不针对具体题目或
站点写死答案；长期开发约束见根目录 `AGENT.md`。

## 2. 总览

```text
入口层
  run.sh / run.bat ──> scripts/interactive_cli.py
  scripts/run_cli.py
  scripts/run_watch.py ─> tuneagent/collector/scheduler.py

交互式链路
  scripts/interactive_cli.py
        │
        v
  AgentEngine ──> LLMClient（DeepSeek Flash）
        │                 │
        │                 └─ 无 Key 或全部失败时：离线规则解析
        v
  MusicToolExecutor
        ├─> NeteaseAdapter / MockNeteaseAdapter
        ├─> platforms/web_search.py（Tavily + DeepSeek + Bing + 可选 Firecrawl Search）
        ├─> platforms/web_fetch.py（HTTP(S) 正文读取与安全校验）
        └─> RealNeteaseDownloader（可选，Cookie + 用户确认）
        │
        v
  CleaningPipeline（去重、收费分类、显式筛选、排序回退）

跑分链路
  scripts/harness_agent.py / tuneagent-harness
        │
        v
  HarnessToolExecutor（文件工具 + 普通 TuneAgent 工具）
        │
        v
  AgentEngine ──> 临时 baseurl/key 的 OpenAI 兼容模型
        │
        v
  <hb_result> + 工作区产物 + .harness-bench/trace.jsonl

采集链路
  scripts/run_watch.py
        │
        v
  Scheduler ──> CollectorRunner
                    ├─> NeteaseChartSource.fetch_raw() / parse()
                    ├─> clean_collected_songs()
                    ├─> 与上一轮成功快照比较
                    └─> CollectorStore（SQLite）
```

## 3. 模块职责

| 模块 | 职责 |
| --- | --- |
| `tuneagent/agent/engine.py` | Agent 多轮循环：组织消息、调用模型、执行工具、发出事件；意图门、模型调用超时裁剪、最终答案策略与 grounding |
| `tuneagent/agent/playbook_registry.py` | 按任务意图/平台加载 playbook（每轮最多 2 个）与 site guide（最多 1 个），记录 `active_playbooks`/`active_site_guides` |
| `tuneagent/agent/playbooks/` | 通用任务方法说明：基础不变量、联网检索、分页统计、视觉证据、实体排序、历史修订、模糊查询、结构化数据 |
| `tuneagent/agent/site_guides/` | 按域名按需加载的通用站点访问说明（当前：知乎、微博、抖音、YouTube） |
| `tuneagent/agent/image_inspect.py` | 受控图片抓取、多图读取、类型/大小/base64 校验、视觉答案解析与错误脱敏 |
| `tuneagent/agent/image_variants.py` | 域名级、内容无关的图片高分辨率变体适配与原始 URL 回退 |
| `tuneagent/agent/web_intent.py` | 确定性识别实时、新闻、梗、出处、图片/GIF/截图、链接和显式 URL 请求 |
| `tuneagent/agent/grounding.py` | 从回答提取 URL，核对当前轮和会话历史中的工具 URL（含成功图片证据），并检查无正文证据声明 |
| `tuneagent/agent/research.py` | 单次请求隔离的 `WebResearchState`、集中安全限额、软预算提示、去重、目标日期/关键来源、按 host 熔断、视觉证据计数和结构化检索轨迹 |
| `tuneagent/evidence.py` | 确定性来源分级：官方原帖/主页、官方 API/RSS、权威媒体转载、第三方平台、公开镜像和搜索摘要 |
| `tuneagent/agent/session_view.py` | 与 Rich 无关的 trace 摘要、中文步骤、Markdown 渲染、回答预览和 CLI 会话历史 |
| `tuneagent/agent/trace_store.py` | 交互式 CLI 最近 25 题 trace 的脱敏、限长与原子轮转落盘 |
| `tuneagent/agent/llm_client.py` | OpenAI 兼容客户端，默认锁定 `deepseek-flash`，工具调用解析、单次请求 timeout 和 `image_url` 视觉请求（默认 4096 输出 tokens，可环境变量配置） |
| `tuneagent/agent/tool_executor.py` | 工具定义、参数校验、音乐搜索/网页搜索/正文抓取/图片理解/下载执行 |
| `tuneagent/agent/events.py` | 与展示层无关的事件对象（文本、工具开始/结束、错误等） |
| `tuneagent/harness.py` | Harness Bench 单题 headless 适配、文件工具、180 秒硬 deadline、最终预留、JSONL 逐题 trace 和结果协议 |
| `tuneagent/agent/intent_parser.py` | 离线规则解析，例如“国风 按热度 前15” |
| `tuneagent/platforms/netease.py` | 网易云公开搜索接口适配 |
| `tuneagent/platforms/mock.py` | 本地 fixture 适配器，供离线演示和测试 |
| `tuneagent/platforms/real_download.py` | 账号标准音质权限检测、受控下载、原子写入、SHA-256 清单 |
| `tuneagent/platforms/web_search.py` | 并发融合 Tavily、DeepSeek Search、Bing 与 Firecrawl Search；规范化 URL、去重并标注来源和 Provider 状态 |
| `tuneagent/platforms/web_fetch.py` | 抓取公开网页，校验 URL/DNS/重定向，提取正文、元数据、srcset/媒体候选；装饰图识别；可选 Playwright 与 Firecrawl；错误分类、有界重试、错误模板存档回退与抓取诊断 |
| `tuneagent/platforms/structured_data.py` | 通用 JSON 响应结构摘要：候选数组路径、字段、数值排序是否真实生效 |
| `tuneagent/platforms/web_auth.py` | 从白名单环境变量读取只读平台 Cookie，按 HTTPS 域名限制发送并在重定向时清除跨域 Cookie |
| `tuneagent/platforms/firecrawl_fetch.py` | Firecrawl 配置与密钥管理：可选 Search API 搜索源（随 Key 默认启用）及默认关闭的公开网页 scrape 后备；封装有界请求、状态解析与凭据脱敏 |
| `tuneagent/cleaning/models.py` | 平台无关的 `Song` 模型 |
| `tuneagent/cleaning/pipeline.py` | 去重、免费/VIP/付费统计、all/free/playable 筛选和清洗报告 |
| `tuneagent/collector/chart.py` | 网易云榜单抓取与解析 |
| `tuneagent/collector/cleaning.py` | 采集批次清洗：去重、非法时长、缺失字段、可用/VIP 统计 |
| `tuneagent/collector/store.py` | SQLite schema、运行记录、原始数据、歌曲、快照、状态 |
| `tuneagent/collector/runner.py` | 单轮采集：抓取 → 保存原始 → 解析 → 清洗 → 对比 → 入库 |
| `tuneagent/collector/scheduler.py` | 固定间隔运行、失败指数退避、优雅停止 |
| `scripts/*.py` | 各运行入口和开发工具 |
| `tests/*` | 离线测试与 fixtures |

## 4. 一次交互请求的数据流

以“国风 按热度 前15”为例：

1. `scripts/interactive_cli.py` 读取输入，交给 `AgentEngine`。
2. `AgentEngine` 把系统提示和用户消息发给 `LLMClient`。
3. 模型返回工具调用，例如 `search_music(keyword="国风", sort_by="hot", limit=15, availability="all")`。
4. `MusicToolExecutor` 校验参数，选择 `NeteaseAdapter`；真实搜索不可用时自动回退 `MockNeteaseAdapter`。
5. 搜索结果进入 `CleaningPipeline`：
   - 按歌曲 ID 或“标准化标题 + 标准化歌手”去重；
   - 默认 `availability=all` 保留全部歌曲，分别统计免费、VIP、付费和费用未知；
   - `free` 只保留 `fee=0`；`playable` 对真实搜索排序后的前 10 个候选调用账号权限检测，只保留当前账号标准音质可访问的歌曲；
   - 真实搜索降级到 Mock 后，`playable` 直接提示“Mock 数据不支持账号权限检测”，不使用 Mock ID 请求真实账号接口；
   - 按请求的排序字段排序；平台没有真实播放/点赞/收藏指标时，使用歌曲 ID 降序作为确定性回退，并在报告中如实说明；
   - 截取目标数量，生成 `CleaningReport`。
   - 未执行账号检测时，歌曲权限状态明确标为“未检测”，不能从 `fee` 推断可下载。
6. `AgentEngine` 把工具结果和清洗报告发回模型，模型组织最终回答。
7. CLI 分别展示收费属性和账号权限；多首下载由模型逐首调用 `download_song`，终端逐首确认，分别汇报结果。

**离线模式**：没有配置模型 Key，或所有模型都失败时，`AgentEngine` 使用 `parse_intent` 解析请求，并用 Mock 适配器完成搜索。这样即使验收现场没有网络或 API Key，CLI 仍能演示完整的清洗流程。

当前仓库只提供 CLI。未来如需其他展示层，可以直接订阅 `AgentEvent` 或消费
`AgentTurnResult.research_trace`；核心 Agent 不依赖具体 UI 框架。

## 5. 网页搜索与正文抓取

需要实时公开资料时，Agent 使用标准 OpenAI 工具调用完成两段式链路：

1. 有可用 Key 时，`web_search(query, max_results)` 并行查询 Tavily Search、
   DeepSeek Search、Bing RSS 和可选的 Firecrawl Search。缺少某个 Key 或
   配置为 `false` 时跳过该 Provider，并在 `provider_status` 中标记
   `disabled`；Firecrawl 搜索在 `FIRECRAWL_API_KEY` 非空且
   `FIRECRAWL_SEARCH_ENABLED` 未显式禁用时启用，Harness 中沿用运行时
   Firecrawl 配置上下文。
2. DeepSeek Search 使用 `POST https://api.deepseek.com/v1/tools/search`，
   复用 `DEEPSEEK_API_KEY`，请求显式设置 `need_content=false`；映射
   `title/url/snippet/summary/date`，并保留 `rerank_score/authority` 作为
   Provider 内可选元数据。网页正文仍只由 `web_fetch` 读取。
3. Firecrawl 搜索使用 `POST https://api.firecrawl.dev/v2/search`，请求只含
   `query`、`limit` 和 `sources=["web"]`，不请求 `scrapeOptions` 正文，也不
   发送平台 Cookie；映射 `data.web` 或 `data` 数组中的
   `title/url/description/date`，摘要按现有规则清洗和限长。搜索源与公开页面
   scrape 后备相互独立，后者仍只由 `TUNEAGENT_FIRECRAWL_FALLBACK=true` 和
   `FIRECRAWL_API_KEY` 条件触发。
4. 各后端有独立超时和有限重试。Tavily 的 401/400/432/433、DeepSeek 的
   401/402/400/403、Firecrawl 搜索的 401/403/402/400/404/413/422 属于不可
   重试错误；429 和 5xx 做有限重试；Firecrawl 搜索超时不重试。超时约 8 秒，
   单个后端失败只记录 `provider_status`，不阻断其他后端。
   `provider_status` 区分 `success`、`empty`、`disabled`、`error`，错误再带
   `error_type`（`auth`、`quota`、`rate_limited`、`timeout`、`network` 等）；
   禁用原因区分 `missing_api_key` 与 `disabled_by_config`。
5. 结果 URL 统一协议与主机大小写、默认端口、末尾斜杠，移除常见跟踪参数，
   再按 URL 去重；Tavily 按其自身 score 排序，DeepSeek 按其自身
   `rerank_score` 排序，Bing 保持原有顺序，Firecrawl 保持返回顺序。不同
   Provider 的分数不互相比较。
6. 使用 Reciprocal Rank Fusion 合并多源排名：每条结果记录
   `provider_ranks` 和 `fusion_score`，同一 URL 的其他来源记录在 `sources`；
   时效、权威来源和域名软上限再参与最终排序。未知域名保持中性，不为任何
   Provider 保留固定优先槽位。
7. 模型获得标题、URL、摘要、发布时间和来源，需要正文依据时选 URL 调用
   `web_fetch(url, max_chars)`。
8. 抓取工具校验地址和 DNS 后发出 HTTP(S) 请求，提取页面标题和可见正文。
9. 结构化正文以 `tool` 消息回传模型，模型据此回答并保留来源链接。

### 检索意图门与答案 grounding

实时信息、新闻、梗、出处、图片/GIF、链接和显式 URL 请求由
`web_intent.py` 确定性识别。模型若未调用任何 Web 工具就准备回答，引擎只
注入一次强制检索要求。模型第二次仍拒绝检索时允许结束，但最终回答附带
“未执行联网检索，可能不含最新信息”的明确提示。

最终回答生成后，`grounding.py` 提取 Markdown 和裸 URL，并核对它们的来源：
当前轮搜索 URL、抓取最终 URL、用户消息 URL，以及同一 CLI 会话之前轮次的
工具 URL。没有有效正文却声称“已阅读/正文确认”也会被识别。发现违规时，
引擎用空工具列表执行一次答案修正；若剩余硬时间不足或修正失败，则使用确定性
清理（移除未核实 URL/Markdown 链接残片，保留 `grounding_violations` 供诊断），
不把内部告警机器文本放进最终答案，也不会循环重写。

### 自适应检索预算

`AgentLimits` 集中保存安全上限：默认工具轮次 12、搜索 6 次、抓取 6 次、
约 90 秒；交互式 CLI 使用搜索 5 次、抓取 12 次、150 秒；Harness 使用独立
预算（平台硬限时 180 秒，内部硬截止 165 秒，最终整理预留 40 秒，研究阶段
125 秒，搜索 5 次且每轮最多 1 个、抓取 12 次、单 URL 抓取上限 15 秒）。
关键来源失败最多重试 3 次；瞬时抓取错误在预算允许时一次有界重试；同一 host
连续瞬时失败达到阈值会在本轮熔断。前 2 次搜索/抓取只是软预算提示，
不阻止调用。每次 Web 工具结果都会附带 `research` 状态：已调用次数、有效
正文数、唯一来源数、连续无新增证据次数、关键来源、搜索/抓取结果分类、
目标日期是否出现、剩余时间和剩余工具轮次，以及要求模型评估“证据是否
足够、还缺什么、下一次调用预期带来什么新信息”的提示。搜索得到候选来源
但尚未抓取时，`research` 会提示先对最相关的原帖、官方页或第三方资料页
调用 `web_fetch`，避免连续只搜索不抓取；搜索上限耗尽后提示改用已有候选
URL 抓取或读取图片。`web_fetch` 支持 `urls` 批量读取（最多 10 页，逐页计
预算）以及 `url` 中的逗号/空白分隔多 URL；抓取结果附带结构化诊断、错误
分类、结构化 JSON 摘要与公开存档回退标记。

goal 命名实体锚点相关性门控位于关键来源识别最前面，对
`official/trusted`、`site_match`、`document`、`official_text` 全部入口生效；
锚点不匹配的结果不会进入 `key_source_urls`，不能靠失败重试兜底。系统只为
通过门控的尚未读取关键来源保留抓取额度，并在临近最终整理前阻止普通搜索
占用最后的抓取轮次；已成功读取的 URL 不重复抓取，关键来源失败则允许在
重试上限内再次读取；重试耗尽后，与 goal 锚点匹配的其它 URL 不再被预留
逻辑阻塞。该机制只重排现有工具轮次，不增加 Harness 模型调用次数。

是否“证据足够”由模型判断，系统不使用 `search_calls >= N` 或
`valid_content_count >= N` 自动代替。系统的确定性停止只有：

- 相同规范化查询不重复请求；已成功读取的规范化 URL 不重复抓取，关键来源
  失败在重试上限内除外；
- 连续两次搜索/正文读取没有新增唯一 URL、来源集合变化或有效正文；
- 搜索/抓取/轮次/时间安全上限；其中搜索次数达到上限时只阻止新的
  `web_search`，同批次中已请求的 `web_fetch`/`inspect_image` 仍可执行；
  若该批次没有实际抓取或图片读取动作，则以 `max_searches` 收尾，避免只
  重复搜索造成无效循环；抓取上限和时间上限保持原有停止语义；
- 模型主动结束检索并回答。

### 受控研究队列

`WebResearchState` 在单题内保存研究任务、来源与相关性信息：

- 用户消息、搜索结果和已读公开页面返回的真实 `<a>` 链接进入已发现集合；
  页面链接放在既有 `metadata.page_links` 中，并区分为分页、归档、日期导航
  或普通引用。系统不根据猜测枚举或批量生成站内 URL；
- 搜索来源在登记时使用 goal 命名实体锚点判断相关性；已知但无关的
  `official/trusted`、document 或 PDF 候选不会进入队列，也不会占用
  `max_web_fetches`。用户直接提供的 URL 保留最高优先级，显式单条
  `web_fetch` 继续兼容既有入口；
- 同一 assistant 消息中的连续 `web_fetch` 调用由一个确定性批次调度，最多
  并发 `max_parallel_fetches=3` 个任务。每个任务先做规范化 URL 去重、
  goal 相关性筛选、预算与关键来源预留检查；
- 同一域名使用独立锁和 `fetch_domain_interval_seconds=0.25` 限速，不同
  域名可并行；静态抓取、Playwright、媒体 HEAD 与 Firecrawl 都受本轮总
  deadline 约束，不会因并行获得额外时间；
- 每题独立缓存只保存状态、最终 URL、renderer、字符数和错误等结构摘要，
  不保存正文。规范化后相同的 URL 后续调用记录为缓存命中，不重复请求；
  关键来源重试仍受既有 `max_key_source_fetch_attempts` 限制；
- 每个执行任务在 trace 中记录 URL、搜索来源、证据等级、登录态/匿名状态、
  传输方式、正文状态、证据摘要、图片候选、分页/归档链接和失败原因。
  并行只减少等待时间，不增加 LLM 调用，也不引入会自行扩张任务的
  LLM 子 Agent 或新的 Harness 工具。

### 公开正文抓取后备

`web_fetch` 的固定顺序为：静态 HTTP 抓取 → 适用的 Playwright 渲染 →
可选 Firecrawl 后备。静态或 Playwright 已取得可读正文时不会调用
Firecrawl；只有静态/渲染失败、正文为空或明确检测到 JS 空壳时才进入后备。
Firecrawl 默认关闭，必须同时设置
`TUNEAGENT_FIRECRAWL_FALLBACK=true` 和 `FIRECRAWL_API_KEY` 才会启用；
搜索源与这个 scrape 后备独立，见上文。

Firecrawl 只接收当前目标公开 URL，不扩展页面，不接收或发送 Harness
临时模型 key，也不接收平台登录态 Cookie。Harness 显式构造只含 Firecrawl
开关与 API key 的运行上下文；平台代理凭据只用于本机传输层，不进入
Firecrawl 请求头或请求体。请求具备超时、响应字节上限、HTTP 状态校验与
脱敏错误；Firecrawl 返回的 `final_url` 仍须通过统一 URL/DNS/私网校验：

- 对外结果保持既有 `ok/url/final_url/title/content/truncated/content_type/
  renderer/metadata/assets/verified_asset_urls/artifact` 字段，后备成功时
  `renderer="firecrawl"`；
- `metadata` 保留主抓取 renderer/错误和
  `firecrawl_fallback=success`；后备失败时工具错误同时保留主路径与
  Firecrawl 路径诊断，不把 403 或空正文伪造成成功；
- 后备属于同一目标 URL 的一次 `web_fetch`，不绕过 `max_web_fetches`、
  工具轮次、单域名限速或本轮 deadline，也不增加模型调用次数；
- 401、重定向到登录页、密码表单或明确的“登录后查看”页面返回访问权限
  边界；若已配置对应平台的只读 Cookie，会先按域限制携带再判断，仍遇到
  登录墙时不调用 Firecrawl、不增加 Cookie，也不继续尝试绕过。

工具结果、trace 与 Harness `hb_result` 对 Firecrawl key、平台 Cookie、
Harness 临时 key、Authorization 头、代理 userinfo 和敏感查询参数执行
脱敏；错误和 trace 不会保存这些值。

### 只读登录态与多源证据分级

登录态不是默认开启，也不通过额外提问或开关触发：`WEIBO_COOKIE`、
`DOUYIN_COOKIE`、`ZHIHU_COOKIE`、`XIAOHONGSHU_COOKIE` 任一非空时，
对应平台配置自动启用。环境值必须是完整 Cookie 请求头；控制字符、缺少
名称/值或格式错误的配置会被忽略。`WEIBO_COOKIE` 仅覆盖 `weibo.com` /
`weibo.cn`，`DOUYIN_COOKIE` 覆盖 `douyin.com` / `iesdouyin.com`，其他
平台同理。Cookie 只在 HTTPS 且目标主机命中允许域名时发送；每次重定向
都会清除旧 Cookie，并按新目标重新判断。Playwright 通过域名作用域写入
Cookie，不设置全局 `extra_http_headers`。

这些 Cookie 只用于只读 GET/HEAD/页面渲染，不用于发帖、关注、点赞、私信
或修改账号状态。它们不得发送给 Firecrawl、搜索 Provider 或其他第三方；
CLI 从不打印 Cookie 值，Harness 只将白名单变量绑定到单次运行上下文。
`fetch_image_safe` 可从已发现候选的来源页继承证据分类，并把该来源页作为
受控 `Referer`；若图片仍返回 401/403，则明确记录访问边界，不伪造来源或
循环绕过。

每个工具结果与 trace 都使用正交审计字段，避免把来源等级、访问方式和
抓取传输混成一个开关：

- `source_class/source_tier/source_label`：官方主页/原帖（1）、官方公开
  API/RSS（2）、权威媒体转载（3）、第三方数据平台或其他第三方公开来源
  （4）、公开镜像/备份（5）、搜索摘要（6）；
- `access_mode`：`anonymous` 或 `authenticated`。后者只表示实际携带了
  匹配域名的配置 Cookie，不保证服务端接受；`auth_profile` 记录平台名，
  不记录 Cookie；
- `transport`：`static`、`playwright` 或 `firecrawl`。Firecrawl 结果始终
  为 `access_mode=anonymous`，不会继承平台 Cookie。

来源等级是模型综合判断的权重而不是抓取开关。搜索摘要只作线索，不进入
有效正文计数；第三方平台和公开镜像可被读取并作为候选，但必须保留等级
标注、不得冒充官方主页字段。系统提示、最终整理指令、确定性候选修正和
来源清单统一要求：官方来源与第三方或镜像冲突时列出双方的值、来源和
差异，不静默择一；只有第三方来源时，第一句给出候选值，第二句明确
“第三方标注，非官方主页直接读取”。客户端最终结果在模型遗漏时还会追加
按等级排序的来源分级说明。

榜单类问题还执行目标月份一致性门控：先读取榜单帖标题和正文前部自称的
月份（如「10月互动榜单」「11月互动榜单来啦」「2026年9月粉丝互动榜」，
支持中文数字和常见变体），与目标年月比较；没有月份声明时才回退到现有
日期字符串判断，发布时间中的目标月份不能覆盖明确声明。相邻或错误月份
榜单帖的配图不会进入 `ranking_post_image` 视觉证据链，其 origin 的
`period_match=false` 并返回 `period_mismatch` 诊断；匹配目标月份且正文
缺少名单的榜单帖会保留一个现有工具轮次，优先 `inspect_image`，防止继续
消耗搜索额度。该限制不增加模型调用次数，也不改变 Harness 总预算。

分页、历史/归档页和日期导航会单独标记，不累计连续无新增证据。搜索正常
返回但无结果、搜索请求失败、已有来源但抓取失败/正文为空分别记录；抓取
失败不会伪装成“搜索无结果”，也不会被直接当作无新增证据停止。用户给出
目标日期而当前正文未出现该日期时，状态提示会建议转向历史页、归档页或
日期限定搜索。

达到安全上限或连续无新增后，系统只额外调用一次模型生成最终回答；若该次
仍返回 `tool_calls`，不再执行工具，直接使用已有结果摘要兜底。模型不可用时
也直接使用结构化摘要。兜底与最终回答都会区分“已读正文节选”和“仅搜索
摘要”，并保留真实来源链接。

### 图片证据理解

`inspect_image(url, question?)` 是受控视觉证据工具，使用当前 `LLMClient`
已配置的模型、`base_url` 和 API key；在 Harness 中即平台下发的
`--baseurl` 与临时 key。请求采用 OpenAI `image_url` 内容项，默认把本地
抓取并校验后的图片编码为 data URI 发送，`max_tokens` 默认 4096（可用
`TUNEAGENT_VISION_MAX_TOKENS` 配置，上限 16384）、`temperature=0`；优先读取
`choices[0].message.content`，仅当 content 为空时从
`reasoning_content` 中提取包含 `answer`/`confidence` 的合法 JSON，
`reasoning_content` 原文不进入工具结果、trace 或最终答案。解析失败时保留
`finish_reason` 与请求的 `max_tokens` 诊断，`finish_reason=length` 不误报为
“图片无法辨认”，且视觉请求不自动重试、不增加每题模型调用次数。视觉系统提示
词保持通用：图表逐点比较、文字/昵称转写、无法辨认时明确标注；任务方法由
`visual_evidence` playbook 按需提供，不再写死具体题目/示例。图片 URL 支持
多图 `urls`、`srcset` 最高分辨率候选和域名变体适配，实际视觉失败或截断时，
最终答案保留脱敏诊断，不能退化成“未找到”。

- 图片 URL 复用 `web_fetch` 的 URL/DNS/私网/重定向校验；仅接受
  PNG/JPEG/WebP/GIF，并校验响应类型与文件魔数。
- 原始图片上限 4 MiB、base64 data URI 上限 6 MiB；错误详情、trace、
  `hb_result` 和最终答案不保存 base64 或临时 key。
- 成功结果返回 `ok`、`image_url`、`answer`、`evidence_type=visual` 和
  `confidence`；`valid_content_count` 不变，另计
  `visual_evidence_count` 与 `vision_model_calls`。
- `inspect_image` 只在用户有图片/GIF/图表/截图意图，或网页正文缺少关键
  字段且正文返回的媒体候选高度相关时触发；榜单/排行类社交帖子正文未含
  名单文字时，也允许读取该帖 `web_fetch` 返回的图片候选。每题默认最多
  1 次；视觉模型请求计入每题总模型调用/工具轮次预算。
- 成功的图片 URL 被 grounding 放行，并可在回答中作为视觉证据来源引用。

`web_fetch` 的边界：

- 只接受 `http/https`，不接受 URL 内嵌用户名或密码；
- 普通域名、重定向目标、媒体 HEAD 和 Playwright 子资源统一经过
  `_validate_remote_url`：无受信代理模式时解析 DNS，拒绝回环、私网、链路
  本地、组播、保留地址和云元数据地址；IPv6 按 `2000::/3` 全局单播范围
  校验并额外排除文档、基准测试、ORCHID、6to4 等特殊网段。
- 仅 Harness 入口可显式启用受信代理上下文，前提是“Harness 平台代理负责
  出网隔离”；该模式允许域名 DNS 交由代理端解析，但普通环境变量代理不会
  全局跳过校验。显式私网/回环/元数据 IP、localhost 和元数据主机在两种
  模式下都硬拦截；若 `NO_PROXY` 绕过代理，仍回退到本地 DNS 校验；
- 限制重定向次数、请求超时、响应字节数和最终正文长度；
- 接受文本、HTML、JSON、XML 和常见图片/视频媒体；不把 PDF 或未知二进制当作正文；
- 用标准库 `HTMLParser` 去除 `script/style/noscript`，不执行网页中的命令；
- 提取 OpenGraph、JSON-LD、懒加载图片和视频候选；HTML 解析保留标签
  class/id/role/aria-label 上下文栈，头像、用户资料图、图标、logo、徽章、
  sprite、emoji、favicon、二维码等上下文图片以及 JSON-LD 中
  Person/Organization/ProfilePage 的图片标记为 `decorative`；内容图在
  截断 `MAX_ASSETS` 前排在装饰图之前，装饰图不会进入榜单图片候选，也不会
  获得 `inspect_image` 预算；用户明确提供的图片仍按既有规则允许读取；
- 媒体查询可对最多 3 个候选执行 HEAD，非媒体查询不做额外验证；
- 默认静态抓取；安装可选 Playwright 后可渲染检测到的 SPA 空壳；
- 默认匿名；配置对应平台的 `WEIBO_COOKIE`、`DOUYIN_COOKIE`、
  `ZHIHU_COOKIE` 或 `XIAOHONGSHU_COOKIE` 后，自动以只读登录态访问允许的
  HTTPS 域名；跨域重定向会清除 Cookie，媒体 CDN 不会自动继承平台 Cookie；
- 可选 Firecrawl 后备只用于公开页面，默认关闭；静态与 Playwright 成功后不调用；
- 不执行写操作，不绕过验证码、付费墙或超出用户配置登录态明确允许的范围；
  登录墙或访问拒绝会作为能力边界返回。

### 检索过程事件

核心引擎不依赖 Rich。每次搜索/抓取/停止都会发出 `STATUS` 事件，并在
`data["web_research"]` 中携带步骤序号、Provider 状态、去重数、抓取结果、
有效正文、耗时、继续/停止原因等元数据。事件和 `AgentTurnResult.research_trace`
不包含完整正文、Cookie、Authorization、临时音频 URL 或模型隐藏推理。
CLI 默认实时显示一行一个紧凑检索步骤和完成摘要，`/trace` 展开最近一次 Web
完整轨迹，`/trace <n>` 只展开指定步骤，
`/history` 显示当前进程内最近 15 组问答。回答预览优先取第一个自然句，
仅在首个自然句超过 60 字时截断。CLI 使用 `session_view.py` 的 trace 摘要和
Markdown 渲染，不复制检索策略。交互式 CLI 在带检索的成功问答后还会通过
`trace_store.py` 将 `timestamp`、`question`、`final_answer` 和脱敏后的
`research_trace` 原子写入 `data/traces/recent_turns.jsonl`，只保留最近 25
条记录；写入前对 API key、平台 Cookie 等敏感值脱敏并限制问题/回答长度，
损坏行会被忽略，写入失败只给出简短提示而不中断当前回答。`/trace` 仍显示
当前进程内最近一次完整 trace 与单步详情。

## 6. 24 小时采集的数据流

1. `run_watch.py` 创建 `CollectorStore` 和 `NeteaseChartSource`，交给 `CollectorRunner`。
2. `Scheduler` 立即执行第一轮，之后按 `interval_seconds`（默认 1800 秒）循环。
3. `NeteaseChartSource.fetch_raw()` 请求公开榜单接口，`save_raw()` 把原始 JSON 写入 `raw_blob`，同一份内容按 SHA-256 去重。
4. `parse()` 把每条 track 转成 `Song`；缺少有效 `id` 或 `name` 的记录计入 `unparsable_count`。
5. `clean_collected_songs()`：
   - 按 ID 和标准化标题 + 歌手去重；
   - 丢弃时长为 0 或负数的记录；
   - **保留 VIP/付费歌曲**；历史兼容字段 `available_count` 只统计 `fee=0`，另有 `vip_count` 统计收费/VIP；
   - 统计专辑、时长、歌手、`fee` 缺失数量。
6. `previous_snapshot()` 取最近一次成功运行的快照，计算：
   - `new_count`：本轮有、上一轮没有；
   - `dropped_count`：上一轮有、本轮没有；
   - `rank_up_count` / `rank_down_count`：共同歌曲的名次变化；
   - `first_seen_count`：数据库中第一次出现的歌曲。
7. `commit_success()` 在一个事务里更新 `song`、`song_snapshot`、`crawl_run` 和 `source_state`。
8. 任一步失败时，`mark_failed()` 记录错误和连续失败次数；调度器按 300 秒起步、逐次翻倍、上限 3600 秒退避。失败不会写入快照，也不会覆盖上一轮成功数据。

第一轮没有历史快照，因此 `new_count = 0`，当前所有歌曲都记为“首次发现”；这是基线，不是异常。

## 7. SQLite 数据模型

| 表 | 作用 |
| --- | --- |
| `crawl_run` | 每轮采集的状态、计数、错误和 `quality_json` |
| `raw_blob` | 原始 JSON 内容，按 SHA-256 主键去重 |
| `raw_payload` | 每轮抓取与原始内容的对应关系 |
| `song` | 去重后的歌曲主档案 |
| `song_snapshot` | 每轮每首歌的排名、上轮排名、排名差、是否新歌 |
| `source_state` | 数据源最近成功、连续失败、累计运行/失败次数 |

时间统一以 UTC ISO 8601 存储，`--status` 显示时转换为本地时间。详细 SQL 和清理方式见 [采集器文档](collector.md)。

## 8. 与初始 Cordis / TypeScript 骨架的关系

项目最初按 DeepSeek Harness / Cordis 的插件化风格搭了一套 TypeScript 骨架。它保留了分层和依赖注入的设计思路，但大部分插件仍是 `not implemented`，不是当前运行路径。

| 初始骨架概念 | 实际 Python 实现 | 说明 |
| --- | --- | --- |
| Agent Loop | `AgentEngine` | 多轮模型/工具循环 |
| LLM Provider | `LLMClient` | 默认锁定 `deepseek-flash` |
| Tool Registry | `MusicToolExecutor` | `search_music`、`check_song_access`、`web_search`、`web_fetch`、`inspect_image`、`download_song` |
| 研究状态/渐进式披露 | `research.py`、`playbook_registry.py`、`playbooks/`、`site_guides/` | 自适应预算/预算保护、按任务和平台加载说明 |
| Web Provider | `platforms/web_search.py`、`platforms/web_fetch.py`、`structured_data.py`、`image_variants.py` | 多源融合搜索、正文/媒体/结构化数据与鲁棒回退 |
| 平台适配 | `platforms/netease.py` | 网易云公开搜索 |
| 清洗 | `cleaning/pipeline.py` | 去重、收费分类、all/free/playable 筛选、排序回退 |
| Bundle / Profile | `run.sh` / `run.bat` / `scripts` | 简化为脚本入口 |

TS 骨架中的 `apps/cli` 保留了一个可选桥接壳，可以转调 Python 单次命令模式；主体 CLI、UI 和采集器都不依赖 Node 或 pnpm。仓库内目前没有老师或课程仓库明确要求“必须使用 TypeScript/Cordis”的依据，因此中期先以 Python 入口完成功能验收，TS 骨架作为“初始架构设计”的说明材料。若后续确认 Cordis 是硬性要求，再实现不桥接 Python 的最小纵向切片。

## 9. 测试策略

测试目标是把网络和模型 API 都隔离掉：

- `tests/test_agent_engine.py`：工具循环、搜索→抓取→回答、模型失败、离线回退、事件；
- `tests/test_adaptive_web_research.py`：自适应继续/停止、受控研究队列并行/限速/缓存、并行调用去重、连续无新增、搜索/抓取/时间上限、最终整理只调用一次、摘要兜底；
- `tests/test_public_research_flows.py`：本地 HTTP fixture 覆盖动态表格、真实分页链接、榜单配图、无关权威源、公开镜像冲突、Firecrawl 403 后备/失败、逐点视觉和登录边界；
- `tests/test_web_auth_evidence.py`：环境 Cookie 自动启用、HTTPS 域名作用域、重定向清除、Playwright 域限定 Cookie、认证边界、Firecrawl Cookie 隔离、图片 Referer、来源分级、官方/第三方冲突、月份门控和飞瓜候选不误跳过；
- `tests/test_deepseek_search.py`：DeepSeek Search 字段映射、`need_content=false`、空结果、401/402/403/429/超时/网络、无 Key 与禁用、Provider 优先级；
- `tests/test_web_search_fusion.py`：四 Provider（含 Firecrawl Search）并发、URL 去重、来源标注、单源降级、全部失败、运行时上下文继承和脱敏；
- `tests/test_playbook_progressive_disclosure.py`：按需 playbook/site guide 选择、基础提示词不写死题目/站点、引擎激活记录；
- `tests/test_structured_site_support.py`：JSON 结构化摘要与排序校验、截断 JSON 摘要、站点说明、认证浏览器登录墙回退、grounding URL 残片清理；
- `tests/test_fetch_resilience.py`：错误分类、有界重试、单 URL/端到端 deadline、host 熔断、错误模板存档回退与结构化抓取诊断；
- `tests/test_generic_workflows.py`：批量分页 URL 读取、计算预算、已知来源时段过滤与社交帖子过滤；
- `tests/test_visual_pipeline.py`：视觉 token 配置、`urls`-only、高分辨率图片变体与 srcset 候选；
- `tests/test_cleaning_pipeline.py`：去重、收费分类、免费筛选、排序回退；
- `tests/test_music_permissions.py`：收费标签、playable 权限场景、权限工具和多首下载；
- `tests/test_collector.py`：榜单解析、清洗指标、SQLite、增量对比、重试、调度；
- `tests/test_netease_adapter.py` / `test_mock_adapter.py`：平台适配；
- `tests/test_real_download.py`：Cookie、下载边界、原子写入；
- `tests/test_web_search.py`：Bing RSS 解析和链接校验；
- `tests/test_web_fetch.py`：标题/正文提取、脚本剔除、截断、HTTP/JSON 错误、协议和私网防护、头像上下文识别与装饰图排序、Firecrawl 搜索开关与抓取后备/预算/脱敏；
- `tests/test_session_view.py`：trace 摘要、中文步骤、Markdown 转义/链接校验、回答预览、历史顺序与截断；
- `tests/test_trace_store.py`：最近 25 条轮转、损坏行容错、密钥/Cookie 脱敏、字段截断、空 trace 忽略与原子替换失败清理；
- `tests/test_fuzzy_research.py`：模糊查询提示字段和“不写死具体梗答案”；
- `tests/test_harness.py`：跑分参数、文件沙箱、trace、结果块和 Key 脱敏；
- `tests/test_interactive_cli.py`：命令、帮助、Cookie 隐藏输入、trace 落盘调用与失败容错和本地命令清理。

运行：

```bash
FIRECRAWL_API_KEY="" FIRECRAWL_SEARCH_ENABLED=false \
  .venv/bin/python -m pytest -q
```

当前 **439 passed, 147 subtests passed**，全部使用本地 fixtures、本地 HTTP
fixture、Fake HTTP 响应、Mock 适配器、Fake 数据源和临时 SQLite；不访问真实网络
和真实模型 API。

## 10. 设计取舍与限制

- **当前平台侧重**：当前主实现是通用公开网页/媒体信息检索，同时保留网易云音乐作为
  课程爬虫与清洗主题的垂直领域模块；Weibo/抖音/知乎/YouTube 等以按需站点说明和
  只读登录态形式提供通用访问经验，尚未实现所有媒体平台的完整专用适配器。
- **检索不是长期学习**：`WebResearchState` 只服务当前用户请求，模型看到的是本轮工具状态和软预算提示；系统不声称模型拥有跨会话经验。
- **搜索 Provider 为可配置多源**：当前为 Tavily、DeepSeek Search、Bing RSS 与 Firecrawl Search（有 Key 且未显式禁用时启用）。DuckDuckGo 已作为历史 Provider 移除；Tavily 和 DeepSeek Search 独立 API 成功且有结果时可能计费，不宣称免费；Firecrawl 搜索仅在配置 Key 后发起请求。
- **公开接口可能变化**：采集器有超时、重试和退避，但不能保证接口永远可用；失败会保留上一轮成功快照。
- **抓取覆盖动态页面但有限制**：默认静态抓取；检测到 SPA 空壳或配置登录态遇到登录墙时可尝试 Playwright，
  登录墙/验证码/403 会如实返回能力边界；公开页面可选 Firecrawl 后备，仍需遵守目标站点访问规则和预算/时间限制。
- **下载只支持标准音质 MP3**：不做 VIP/版权绕过，不做批量下载。
- **采集器只存元数据**：不下载音频；原始 JSON 约 330 KB/轮，长期运行时可按文档清理旧原始数据。
- **对话状态在进程内**：CLI 持久化输入历史和最近 25 条脱敏检索 trace（`data/traces/recent_turns.jsonl`），更早的完整会话不保留；Harness 逐题 trace 保留最近 3 个轮次目录（`data/harness_runs/`）；采集数据则持久化在 SQLite。
- **Harness 有端到端硬时限**：平台限时 180 秒，内部硬截止 165 秒，最终整理预留 40 秒；模型不可用时会拒绝提交离线降级结果，需要平台/用户按规则续跑。
- **排序指标有回退**：网易云公开接口不提供播放/点赞/收藏量，相关排序使用歌曲 ID 降序，并在报告中明确说明，不假装是真实热度。
- **TS 骨架不是生产代码**：它用于说明初始架构，当前主流程不需要 Node/pnpm。

## 11. 后续演进

当前阶段以课程验收和稳定的通用检索/Harness 能力为主；后续计划：

1. **知识检索 + 媒体内容双域领域包**：在统一 Agent 内核和现有 playbook / site guide /
   平台适配机制上，按需加载知识检索（知乎、CSDN、官方文档、Wikipedia、学术论文等）
   与媒体内容检索（微博、小红书、抖音、B 站、YouTube、音乐与长视频平台等）两个
   独立领域包；
2. **领域路由与显式模式**：支持按自然语言意图路由或用户显式选择领域包，共享搜索、
   抓取、视觉、证据分级、预算、安全与 trace；
3. **统一数据与证据接口**：将网易云音乐模块纳入媒体域接口，继续完善官方数据源、
   分页/批量抓取、表格提取与完整性校验；
4. **课程相关兼容性**：按实际课程要求和老师反馈决定是否保留或扩展 TS/Cordis 骨架，
   不无依据地维护两套完整产品。

相关文档：[README](../README.md)、[采集器](collector.md)、[交互式 CLI](interactive-cli.md)、[真实下载](real-download.md)、[中期演示清单](midterm-demo.md)。
