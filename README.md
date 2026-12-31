# TuneAgent

TuneAgent 是一个面向“数据爬虫与清洗”课程的本地检索 Agent。它用自然语言接收问题，
调用多源搜索、公开网页抓取、图片证据读取和来源校验工具，依据真实工具结果组织带
来源的回答；同时提供 Harness Bench headless 适配器和网易云音乐检索/清洗/采集
领域模块。

当前项目的核心主线是**通用网页与媒体信息检索 Agent**，入口是交互式 CLI、
Harness Bench 适配器和 24 小时采集器。仓库中另外保留了早期按 DeepSeek
Harness / Cordis 风格搭建的 TypeScript 架构骨架，作为初始设计参考，不参与主
运行流程。

## 项目定位与当前阶段

- **通用检索 Agent（主线）**：针对自然语言问题完成查询规划、多源搜索、正文抓取、
  图片读取、证据分级、grounding 校验和带来源回答；支持 Harness Bench 的单题
  headless 模式和 180 秒硬时限。
- **网易云音乐领域模块（课程主题实践）**：保留公开搜索、清洗、权限检测、受控下载
  和 24 小时榜单采集，用于展示“抓取 → 清洗 → 权限 → 持久化 → 跨批次对比”的
  完整数据链路。
- **后续规划**：在统一 Agent 内核上扩展“知识检索 + 媒体内容检索”双领域包，
  详见[未来方向](#未来方向知识与媒体内容双域检索-agent)；该部分为规划，不是当前
  已完成能力。

## 核心能力

### 检索与 Agent 设计

- **渐进式披露**：核心系统提示词只保留长期不变量；任务方法按需从
  `tuneagent/agent/playbooks/` 加载（联网检索、分页统计、视觉证据、实体排序、
  历史修订、模糊查询、结构化数据等），平台访问经验按需从
  `tuneagent/agent/site_guides/` 加载（当前含知乎、微博、抖音、YouTube 的通用
  说明），每轮最多加载 2 个 playbook 和 1 个站点说明。
- **多源网页搜索**：Tavily、DeepSeek Search、Bing RSS 与 Firecrawl Search
  并行查询，使用 RRF 融合 Provider 排名，再叠加时效、权威来源和域名多样性重排；
  各 Provider 独立超时、错误类型和状态隔离。
- **自适应研究状态**：单次请求隔离的 `WebResearchState` 管理搜索/抓取预算、
  软预算提示、关键来源保留、重复查询/URL 去重、连续无新增证据停止和结构化
  trace；默认交互式 Agent 为搜索 5 次、抓取 12 次、12 轮、150 秒，Harness
  使用独立硬时限预算。
- **模糊查询与强制检索**：实时信息、新闻、梗、出处、图片/GIF 和显式 URL 问题
  必须先检索；模糊名称/绰号/谐音类问题先做可见的简短检索方向规划，并拆分核心
  别名分别查找。
- **证据 grounding 与来源分级**：区分官方原帖/主页、官方 API/RSS、权威转载、
  第三方平台、公开镜像和搜索摘要；检查最终回答引用的 URL 是否来自当前轮或同
  会话工具结果，检查无正文却声称“已读取正文”等表述；违规时执行一次无工具修正，
  仍失败则清理未核实链接并在结果中保留违规记录。
- **候选优先与诚实边界**：候选值优先放在第一句，证据边界放在后续；官方字段
  不可得但搜索摘要/第三方有直接候选时仍给出候选并标注来源等级，不用频道分类
  代替具体条目，不编造未公开字段。
- **BadRequest 自愈**：工具调用历史按完整消息组裁剪；HTTP 400 时保留安全历史并
  重试一次，仍失败才进入离线回退。

### 抓取、视觉与鲁棒性

- **公开网页读取 `web_fetch`**：静态抓取 → 可选 Playwright 动态渲染 → 可选
  Firecrawl 公开页面后备；提取正文、OpenGraph、JSON-LD、`srcset` 高分辨率图片
  候选、视频和分页链接；按 HTML 上下文识别头像/图标等装饰图并置后。
- **安全边界**：阻止本机、私网、云元数据地址和危险重定向；Playwright 子资源和
  媒体 HEAD 复用同一套 URL/DNS 校验；登录态 Cookie 只按 HTTPS 域名作用域发送，
  跨域重定向清除，不发送给 Firecrawl 或其他第三方。
- **通用抓取鲁棒性**：统一失败分类（timeout / connection / http_4xx /
  http_5xx / access_boundary / deadline 等）；瞬时错误一次有界重试；按 host 连续
  3 次瞬时失败触发本轮熔断；短错误模板页自动尝试公开存档回退并标记镜像来源；
  抓取诊断写入工具结果和 trace。
- **批量页面读取**：`web_fetch` 支持 `urls` 数组（最多 10 页，逐页仍计预算）
  并兼容 `url` 中逗号/空白分隔的多 URL；适合分页列表读取和多候选核验。
- **结构化数据校验**：JSON 响应生成 `metadata.structured_data_summary`，在截断前
  基于完整内容摘要候选数组、字段和数值排序是否真的生效，帮助识别“请求排序参数
  但服务端未排序”等情况。
- **视觉证据 `inspect_image`**：支持多图一次读取与仅传 `urls`；视觉输出预算默认
  4096 tokens，可用 `TUNEAGENT_VISION_MAX_TOKENS` 配置（上限 16384）；优先尝试
  高分辨率图片变体并保留原图回退；可视化结论不能冒充网页正文。
- **180 秒端到端 deadline（Harness）**：平台硬限时 180 秒，进程启动即计时；
  内部硬截止 165 秒（15 秒安全边际），最终整理预留 40 秒，研究阶段 125 秒；
  模型调用、抓取、视觉请求均按剩余时间裁剪；临近截止时跳过模型修正并输出已有
  证据的确定性有限回答。

### Trace 与可观测性

- 交互式 CLI 将带检索的成功问答脱敏写入 `data/traces/recent_turns.jsonl`，保留
  最近 **25** 条；问题/回答限长，API Key、Cookie 等敏感值脱敏，原子替换写入。
- Harness Bench 每题生成逐题 trace 到 `data/harness_runs/`（按 30 分钟窗口归组，
  保留最近 3 个 `run_*` 目录；失败时回退到 `.harness-bench/trace.jsonl`），包含
  system/user/assistant/tool 记录、工具参数与结果，敏感信息脱敏。
- Harness 临时模型 Key 只存在于当前进程，错误输出和 trace 中统一脱敏。

## 当前工具与真实运行边界

| 工具 | 作用 | 真实运行边界 |
| --- | --- | --- |
| `search_music` | 搜索网易云音乐并执行清洗 | `all` 展示全部，`free` 仅 fee=0，`playable` 检测排序后的前 10 个真实搜索候选；Mock 不执行账号权限检测 |
| `check_song_access` | 检查最多 10 首歌的标准音质权限 | 只检查权限，不下载音频，不返回临时音频 URL 或 Cookie |
| `web_search` | 融合 Tavily、DeepSeek Search、Bing RSS、Firecrawl Search | 有 Key 的 Provider 并行请求，缺 Key 自动跳过；独立超时与错误状态隔离 |
| `web_fetch` | 读取正文、元数据、媒体候选和批量页面 | 静态/Playwright/Firecrawl；不访问私网；结构化摘要与抓取诊断；可选公开存档回退 |
| `inspect_image` | 读取一张或多张公开图片的视觉证据 | PNG/JPEG/WebP/GIF；多图一次调用；每题最多 1 次；不返回图片二进制/base64 |
| `download_song` | 下载用户有权访问的网易云歌曲 | 需要用户自己的 Cookie 和终端逐首确认；只支持标准音质 MP3，不绕过 VIP/版权限制 |

Harness Bench 入口使用单独的工具集：`read_file`、`write_file`、`list_files`、
`web_search`、`web_fetch`、`inspect_image`；不开放音乐搜索/下载工具。

交互式 Agent 的典型链路是：用户问题 → 意图判断/检索规划 → `web_search`
获取候选 → `web_fetch` 读取正文/图片候选 → 必要时 `inspect_image` 读取图片证据
→ 模型依据工具结果回答并保留来源。抓取失败时会明确说明失败，不把搜索摘要冒充
原文。

## 快速开始

### 方式一：安装成全局命令（推荐）

安装一次后，在任意目录输入 `tuneagent` 启动，和 `codex` 的用法类似。

**Linux**

```bash
./install.sh          # 如果提示权限不足，先运行 chmod +x install.sh
```

看到“安装完成”后，关闭当前终端再重新打开，运行：

```bash
tuneagent
```

**Windows**

双击项目根目录的 `install.bat`。看到“安装完成”后关闭窗口，重新打开 PowerShell
或 CMD，运行：

```bat
tuneagent
```

**macOS**

已预留同样的 Unix 安装脚本，可尝试 `./install.sh`；课程验收以 Linux / Windows
为准。

安装脚本会优先使用 `uv`，没有就自动准备 `pipx`，只安装命令行需要的 `.[cli]`
依赖。安装采用 editable 模式：以后 `git pull` 更新代码会直接生效，只有依赖发生
变化时才需要再跑一次安装脚本。

### 方式二：一键脚本（不安装全局命令）

- **Linux / macOS**：在项目根目录运行 `bash run.sh`
- **Windows**：双击项目根目录的 `run.bat`

脚本会在项目内创建 `.venv`，安装轻量的 `.[cli]` 依赖，然后直接启动 CLI。

### 手动启动（开发调试）

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -e ".[cli]"
python scripts/interactive_cli.py
```

需要完整测试、下载或浏览器 Cookie 支持时：

```bash
python -m pip install -e ".[all]"
```

需要动态页面渲染（Playwright）时：

```bash
python -m pip install -e ".[browser]"
python -m playwright install chromium
```

### 配置模型与搜索

```bash
cp .env.example .env
```

在 `.env` 中填写：

```dotenv
DEEPSEEK_API_KEY=your-deepseek-api-key
# 可选网页搜索；缺少 Key 时自动跳过对应 Provider
TAVILY_API_KEY=your-tavily-api-key
TAVILY_ENABLED=true
DEEPSEEK_SEARCH_ENABLED=true
FIRECRAWL_API_KEY=your-firecrawl-api-key
FIRECRAWL_SEARCH_ENABLED=true
```

默认模型在 `config/llm_models.toml` 中锁定为 `deepseek-flash`。API Key、Cookie
等敏感凭据只通过环境变量读取，不写进配置文件或仓库。

- **Tavily**：直接通过标准库 `urllib` 调用官方 Search REST API；认证失败、额度
  不足或参数错误不重试，只有网络超时/HTTP 429 做有限重试。
- **DeepSeek Search**：使用官方独立接口 `POST https://api.deepseek.com/v1/tools/search`，
  复用 `DEEPSEEK_API_KEY`，`need_content=false`，正文仍由 `web_fetch` 读取。
- **Firecrawl Search**：`FIRECRAWL_API_KEY` 非空且未显式禁用时作为第 4 个搜索源
  参与融合；不请求正文、不继承平台 Cookie。
- 不填 Key 也能运行：CLI 进入离线规则模式，使用本地 Mock 数据和规则解析；在线
  模型全部失败时当前请求回退到离线模式。

## 主要入口

| 入口 | 命令 | 说明 |
| --- | --- | --- |
| 全局 CLI 命令 | `tuneagent` | 安装后可启动交互式 CLI |
| 交互式 CLI | `python scripts/interactive_cli.py` | 主入口，支持对话、工具调用、`/trace`、`/history`、下载确认 |
| Harness 适配器 | `tuneagent-harness --baseurl ... --key ... prompt "..."` | 单题 headless 跑分入口，输出 `<hb_result>` 与 JSONL trace |
| 仓库脚本入口 | `./scripts/harness_agent.py ...` | 与 `tuneagent-harness` 等价的脚本形式 |
| 单次命令模式 | `python scripts/run_cli.py '国风 按热度 前15'` | 调试/自动化；默认 Mock，加 `--real` 使用网易云公开搜索 |
| 24 小时采集 | `python scripts/run_watch.py --once/--status` | 采集新歌榜、查看状态或常驻运行 |

交互式 CLI 支持 `/trace`（完整检索过程）、`/trace 3`（单步详情）、`/history`
（当前进程最近问答预览）、`/model`、`/login`、`/clear`、`/help` 等命令。
默认紧凑显示一行一个步骤，不打印完整正文、Cookie 或 API Key。

## Harness Bench 适配

`tuneagent-harness` 是面向 Harness Bench 的单题 headless 适配器（详见
[docs/harness-bench.md](docs/harness-bench.md)）：

- 接收平台传入的 `--baseurl`、`--key` 和 `prompt`，先通过 `/models` 发现模型
  ID，也支持 `HARNESS_BENCH_MODEL` 覆盖；
- 只处理一个 prompt 后退出，不读 stdin、不启动终端 UI、不请求交互确认；
- stdout 只输出一个 `<hb_result>{"answer":...,"outputs":[...],"trace":...}</hb_result>`
  结果块，诊断写到 stderr；
- 提供 `read_file`、`write_file`、`list_files` 文件工具（路径限制在工作目录内）
  和 `web_search`、`web_fetch`、`inspect_image`；
- **硬时限**：平台限时 180 秒；内部 165 秒硬截止，最终整理预留 40 秒；模型调用
  和工具调用按剩余时间裁剪，临近截止使用已有结果确定性收尾；
- 模型不可用或进入离线降级时会拒绝提交，避免把降级结果当作正式答案；平台会
  标记该题未受理，续跑时只重做未受理题目，已受理题目自动跳过；
- 逐题 trace 默认写入 `data/harness_runs/<run>/<timestamp>_<prompt_hash>.jsonl`
  （保留最近 3 轮；失败时回退到任务目录 `.harness-bench/trace.jsonl`）。

## 网易云音乐领域模块

网易云音乐模块是课程“数据爬虫与清洗”主题的完整垂直场景，保留在交互式 CLI
中，不参与 Harness 检索考试的默认工具集：

- **搜索与清洗**：默认展示全部歌曲，按歌曲 ID 和“标准化标题 + 歌手”去重，
  统计免费/VIP/付费，支持 `all` / `free` / `playable` 筛选和排序回退说明；
- **账号权限检测**：复用标准音质歌曲地址接口逐首检查权限，只返回状态，不下载
  音频、不暴露临时 URL；
- **受控下载**：使用用户自己的网易云 Cookie，只下载标准音质 MP3；多首歌曲逐首
  调用 `download_song` 并逐首确认；
- **24 小时采集**：默认每 30 分钟抓取网易云新歌榜，保存原始 JSON、歌曲档案、
  榜单快照与质量报告到 SQLite；失败按 300s → 3600s 退避且不覆盖上一轮成功快照；
  支持跨批次新上榜/掉榜/排名变化对比。

配置在 `config/watch.toml`；详细说明见 [采集器文档](docs/collector.md) 和
[真实下载与 Cookie](docs/real-download.md)。

## 项目结构

```text
AGENT.md                       长期开发与改进约束（必读）
tuneagent/
  agent/
    engine.py                  Agent 循环、工具调度、答案策略、grounding
    research.py                自适应检索状态、预算、关键来源、host 熔断
    llm_client.py              模型客户端、视觉调用与单次 timeout
    playbook_registry.py       按需加载 playbook 与 site guide
    playbooks/                 通用任务 playbook（base、检索、分页、视觉等）
    site_guides/               按平台按需加载的站点说明
    image_inspect.py           图片安全抓取、多图与视觉证据解析
    image_variants.py          域名级图片高分辨率变体适配
    grounding.py               引用与证据一致性校验
    trace_store.py             CLI 最近 25 条脱敏 trace 持久化
    tool_executor.py           工具 schema 与执行器
    web_intent.py              检索/图片意图识别
    session_view.py            CLI trace 摘要与 Markdown 渲染
  platforms/
    web_search.py              多源搜索与 RRF 融合
    web_fetch.py               静态/Playwright/Firecrawl 抓取、安全与回退
    structured_data.py         JSON 结构化摘要与排序校验
    web_auth.py                只读域限定 Cookie
    firecrawl_fetch.py         Firecrawl 搜索/抓取
    netease.py / mock.py       网易云公开搜索与离线 Mock
    real_download.py           权限检测与受控下载
  cleaning/                    歌曲模型、去重与清洗管线
  collector/                   榜单抓取、SQLite、跨批次对比、调度
  evidence.py                  来源分级与证据元数据
  harness.py                   Harness Bench 适配器与硬时限配置
  cli_entry.py                 全局命令入口
scripts/                       CLI、Harness、采集、评测与分析脚本
config/                        模型、搜索排序、证据来源、采集器配置
tests/                         离线测试与 fixtures
docs/                          架构、采集、Harness、评测与交接文档
apps/ packages/ profiles/      早期 Cordis / TypeScript 架构参考（不参与主流程）
data/ logs/ downloads/         运行数据、日志、下载（.gitignore 排除）
```

运行时会生成 `data/`、`logs/`、`downloads/` 等目录，运行数据已在 `.gitignore`
中排除。

## 测试与验证

测试需要完整依赖（含 pytest 等）：

```bash
python -m pip install -e ".[all]"
FIRECRAWL_API_KEY="" FIRECRAWL_SEARCH_ENABLED=false \
  .venv/bin/python -m pytest -q
```

> 说明：如果本地 `.env` 配置了 Firecrawl Key/搜索开关，直接运行某些网络隔离测试
> 可能触发额外的 Firecrawl 请求计数；用上面的空环境变量覆盖可保持离线测试确定性。

当前全量离线测试 **439 passed, 147 subtests passed**，覆盖：

- Agent 循环、离线回退、意图门、模糊查询规划、候选优先与答案策略；
- 自适应检索预算、受控研究队列、并行抓取、去重、来源分级与 grounding；
- 多源搜索融合（Tavily / DeepSeek / Bing / Firecrawl）、错误与状态隔离；
- 网页解析、SSRF/DNS/重定向安全、媒体候选、视觉读取、多图与高分辨率变体；
- 执行错误分类、单 URL 时限、瞬时重试、host 熔断、存档回退与截断 JSON 摘要；
- Harness 协议、180 秒硬 deadline、文件工具、trace 落盘与脱敏；
- 网易云搜索、清洗、权限、下载、Cookie、24 小时采集与调度。

测试全部使用本地 fixtures、Fake HTTP 响应、Mock 适配器和临时 SQLite，不会访问
真实网络。评测问题清单在 `tests/fixtures/web_eval_cases.json`，用于在线验收时
逐条记录 Provider 状态、调用次数、停止原因和引用；该清单不会被全量离线测试联网
执行。历史评测记录见 [docs/eval-baseline.md](docs/eval-baseline.md)、
[docs/eval-media.md](docs/eval-media.md)、
[docs/eval-search-rrf.md](docs/eval-search-rrf.md)。

本地复现 Harness trace 分析：

```bash
python scripts/analyze_harness_run.py
```

## 未来方向：知识与媒体内容双域检索 Agent

> 以下为后续规划，当前尚未实现完整多平台适配器，也不应被理解为已支持全部平台。

当前项目已经具备通用检索内核、渐进式披露的 playbook/site guide、只读登录态、
证据分级、抓取回退和 trace 基础设施。后续计划在**同一个 Agent 内核**上拆分两个
可按需加载的独立领域包，共享搜索、抓取、视觉、预算、安全与 trace 基础设施：

- **知识检索领域包**：知乎、CSDN、技术社区、官方文档、Wikipedia、GitHub、
  学术论文/标准与公开资料等，面向资料查找、技术问答、学习与事实核验；
- **媒体内容检索领域包**：微博、小红书、抖音、B 站、YouTube、网易云音乐、
  QQ 音乐、腾讯视频、爱奇艺等，面向社交内容、榜单、视频/音乐元数据与媒体资料
  检索。

未来扩展方式：

1. 通过自然语言意图路由或显式模式选择加载对应领域包；
2. 以 playbook / site guide / 平台适配器沉淀各平台合法只读访问方式；
3. 统一来源分级、证据 schema、时间预算、失败回退和离线回归测试；
4. 网易云音乐模块作为媒体域的已有实现基础保留并逐步纳入统一媒体域接口。

当前已落地的相关基础包括：知乎/微博/抖音/YouTube 的通用站点说明、公开网页
只读登录态、通用网页检索与证据管线，以及网易云音乐垂直模块。所有平台扩展继续
遵守合规边界：不绕过登录墙/验证码/付费墙/版权或 DRM 限制，不把 Cookie 发送给
第三方，只做公开或用户明确授权的合法只读访问。

## 与 DeepSeek Harness / Cordis 骨架的关系

项目最初按 DeepSeek Harness / Cordis 的插件化分层搭建了一套 TypeScript 骨架：
`apps/cli`、`packages/core/*`、`packages/llm/llm-deepseek`、`packages/fs/*`、
`packages/web/*`、`packages/bundle/minimal`、`profiles/minimal`。这套骨架保留了
“能力接口 / provider / consumer / agent loop”的设计思想，但大部分插件仍是
`not implemented`，不参与当前运行路径。

当前实际运行和测试的主实现是 Python `tuneagent/`；TS 骨架作为初始架构设计
说明保留在仓库中，主体 CLI、Harness 适配器和采集器都不依赖 Node 或 pnpm。

| 初始骨架概念 | 实际 Python 实现 |
| --- | --- |
| Agent Loop | `tuneagent/agent/engine.py` |
| LLM Provider | `tuneagent/agent/llm_client.py` |
| Tool Registry | `tuneagent/agent/tool_executor.py` |
| 研究状态/预算 | `tuneagent/agent/research.py` |
| Web Provider | `tuneagent/platforms/web_search.py`、`web_fetch.py` |
| 视觉证据 | `tuneagent/agent/image_inspect.py` |
| 平台适配 | `tuneagent/platforms/netease.py` |
| 清洗管线 | `tuneagent/cleaning/pipeline.py` |
| Harness 适配 | `tuneagent/harness.py` |
| 运行配置 | `run.sh` / `run.bat` / `scripts/*.py` |

更完整的模块图和数据流见 [架构文档](docs/architecture.md)。

## 文档

- [AGENT.md](AGENT.md)：长期开发约束与改进原则（必读）
- [架构说明](docs/architecture.md)
- [Harness Bench 适配器](docs/harness-bench.md)
- [项目进度交接](docs/progress.md)
- [交互式 CLI](docs/interactive-cli.md)
- [真实下载与 Cookie](docs/real-download.md)
- [Cookie 获取指南](docs/cookie_guide.md)
- [24 小时采集器](docs/collector.md)
- [BadRequest 自愈](docs/badrequest-recovery.md)
- [中期验收演示清单](docs/midterm-demo.md)（历史文档）

## 合规说明

- 采集器只保存公开榜单的歌曲元数据，不下载音频。
- 真实下载需要用户自己的网易云 Cookie，只允许下载账号有权访问的内容；不绕过
  VIP、地区、版权或 DRM 限制。
- 公开网页抓取不访问本机、私网或云元数据地址；登录态仅用于匹配域名的合法只读
  页面，不发送给第三方。
- 下载的音频和 Cookie 不应提交到 Git，也不应对外分发。
- 本项目仅用于课程学习与演示，请遵守相关平台服务条款和当地版权法律。
