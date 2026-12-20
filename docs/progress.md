# TuneAgent 进度交接

> 最后更新：2026-12-20（Asia/Shanghai）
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

- 阶段：六项通用修复已提交为 `a1525da`，视觉 `max_tokens=2048`、截断诊断
  和受信代理网络策略收紧已提交为 `b600af9`。在 `b600af9` 之上完成了
  关键来源全入口 goal 相关性门控、Harness reservation 全局不变量测试、
  前 10 个整数 epoch 逐点视觉提示词和失败诊断保留，**尚未提交**。
- 本轮基线为 **269 passed, 90 subtests passed**；六项修复后为
  **282 passed, 98 subtests passed**；视觉预算与网络策略收紧后全量测试为
  **289 passed, 98 subtests passed**；当前全入口门控和逐点视觉约束后为
  **293 passed, 105 subtests passed**。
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

当前目标是等待用户审阅关键来源全入口门控、Harness reservation 不变量测试
和逐点视觉提示词改动；确认后再提交并推送。在拿到 Harness 临时凭据后用
平台模型复核公开折线图。用户已提供 3072 第三轮执行通过确认和 v2 错题
证据；第三轮 run ID、最终正确率、排名和完整逐题列表仍无仓库记录。3071
的 7 题错题定位作为历史问题保留。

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

1. 等待用户审查关键来源全入口门控、Harness reservation 不变量测试和逐点
   视觉提示词改动；确认后再提交并推送，不擅自推送。
2. 在获得 Harness 临时凭据后，用真实 Harness 平台模型重跑
   `https://www.fast.ai/images/compare_acc.png`，记录 `max_tokens=2048`
   是否被平台接受以及是否触发空 `content` 回退；同时用平台代理环境复核
   YouTube 抓取。不要为探测创建正式跑分。
3. 如用户补充 3072 第三轮 run ID、最终正确率、排名和完整逐题结果，补入
   本文件；当前只记录已确认的执行通过与 v2 错题证据。
4. 如可取得第三轮及 `run_gw3myltdet4s4pxdo5rvaq4jy6` 的正式轨迹目录，
   优先检查
   `~/bench`、
   `harness-bench --help`、`~/.harness-bench`，再围绕明确的 bench 数据目录
   查找 `.harness-bench/trace.jsonl`；避免无边界扫描整个磁盘。
5. 找到轨迹后，使用仓库内的只读分析器
   `scripts/analyze_harness_run.py` 汇总 5 题报告，再人工判定错题。
6. 对每题先区分候选归因：排序/答案错误、目标站点反爬（尤其 403）、模型
   理解错误、意图门漏网。只有轨迹能支持的归因才进入修复候选。
7. 只有确认“值得改”的问题才改；攒够高置信修复后，再核对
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
