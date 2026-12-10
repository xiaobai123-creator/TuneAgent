# TuneAgent

TuneAgent 是一个面向“数据爬虫与清洗”课程的本地 Agent。它可以用自然语言搜索公开网页并读取正文、搜索并清洗网易云音乐，也可以每 30 分钟自动采集网易云新歌榜，把原始数据、清洗结果和榜位变化持久化到 SQLite。

当前项目的核心实现是 Python，入口是交互式 CLI 和 24 小时采集器；仓库里另外保留了一套早期按 DeepSeek Harness / Cordis 风格搭建的 TypeScript 架构骨架，作为设计参考，不参与主运行流程。

## 现在能做什么

- **自然语言搜索**：输入“国风 按热度 前15”，Agent 调用搜索工具，默认返回完整结果，并分别展示收费属性和账号权限。
- **数据清洗**：按歌曲 ID 和“标准化标题 + 歌手”去重、排序并统计免费/VIP/付费；不再把收费歌曲默认丢弃。
- **联网搜索**：有可用 Key 时并行查询 Tavily、DeepSeek Search 与 Bing RSS，并使用 RRF 融合 Provider 排名；叠加时效、权威来源和域名多样性重排。
- **自适应检索预算**：模型根据工具结果自行判断证据是否足够；前 2 次搜索/抓取只是提示，不硬性拦截。系统只保留搜索 6 次、抓取 6 次、12 轮、约 90 秒的安全上限，并在达到上限或连续无新增证据时要求模型基于已有结果作有限回答。
- **模糊查询规划**：对热梗、谐音、错别字、人物绰号和“网页版链接/最早出处”类问题，模型先用简短可见方向规划互补搜索；候选理解只用于搜索，不作为事实回答。
- **强制检索意图门**：实时信息、新闻、梗、出处、图片/GIF、链接和显式 URL 请求必须先检索；模型跳过检索时只拦截一次，仍拒绝检索则明确标注“可能不含最新信息”。
- **证据 grounding**：最终回答会检查引用 URL 是否来自当前轮或同一会话之前的工具结果，并检查无正文却声称“已阅读正文”等表述；违规时执行一次无工具修正。
- **BadRequest 自愈**：工具调用历史按完整消息组裁剪；HTTP 400 时保留安全历史并重试一次，仍失败才进入离线回退。
- **网页正文与媒体读取**：Agent 可读取公开网页正文，并提取 OpenGraph、JSON-LD、图片和视频候选；媒体题会验证部分图片直链，可选 Playwright 处理动态页面。系统继续阻止本机、私网和云元数据地址。
- **账号权限检测**：复用标准音质歌曲地址接口逐首检查当前账号权限，只返回状态，不下载音频、不暴露临时 URL。
- **受控下载**：使用自己的网易云 Cookie，只下载标准音质 MP3；多首歌逐首确认、逐首汇报，不绕过 VIP 或版权限制。
- **24 小时采集**：定时抓取网易云新歌榜，保存原始 JSON、歌曲档案、每轮榜单快照和质量报告。
- **跨批次对比**：统计新上榜、掉榜、排名上升/下降，并保留上一轮成功快照。
- **可选 Web UI**：Gradio 界面包含音乐 Mock 搜索和真实联网问答；联网问答使用可折叠面板展示检索过程。
- **离线测试**：231 个测试，不依赖真实网络和模型 API。

## 当前工具与真实运行边界

| 工具 | 作用 | 真实运行边界 |
| --- | --- | --- |
| `search_music` | 搜索网易云音乐并执行清洗 | `all` 展示全部，`free` 仅 fee=0，`playable` 检测排序后的前 10 个真实搜索候选；Mock 不执行账号权限检测 |
| `check_song_access` | 检查最多 10 首歌的标准音质权限 | 只检查权限，不下载音频，不返回临时音频 URL 或 Cookie |
| `web_search` | 融合 Tavily、DeepSeek Search 与 Bing RSS | 有 Key 的 Provider 并行请求；各源独立超时、错误类型和状态隔离 |
| `web_fetch` | 读取正文、元数据和媒体候选 | 默认静态抓取；媒体题可 HEAD 验证图片；安装 `.[browser]` 后可选 Playwright；不访问私网 |
| `download_song` | 下载用户有权访问的歌曲 | 真实下载，需要用户自己的 Cookie；多首请求逐项调用并逐首确认 |

交互式 Agent 的典型链路是：用户请求 → 模型判断是否需要实时资料 →
`web_search` 获取标题和 URL → `web_fetch` 读取正文 → 模型依据正文回答并保留来源。
如果抓取失败，回答会说明失败，不会把搜索摘要冒充为原文。

CLI 默认显示一行一个紧凑检索步骤，例如 `[1] 搜索 “…” · 成功`、
`[2] 读取《页面标题》 · 成功`，检索结束后显示
“检索完成：阅读 2 篇正文 · 用时 18 秒”。输入 `/trace` 查看完整过程，
`/trace 3` 只查看第 3 步详情，包括实际搜索词、来源品牌、页面链接和错误状态；
输入 `/history` 查看当前进程内最近 15 组用户问题与回答预览；回答预览优先展示
第一个自然句，超过 60 字再截断。
`/verbose` 已移除。检索过程不会打印完整正文、Cookie 或 API Key。

## 快速开始

### 方式一：安装成全局命令（推荐）

安装一次后，在任意目录输入 `tuneagent` 就能启动，和 `codex` 的用法类似。

**Linux**

```bash
./install.sh          # 如果提示权限不足，先运行 chmod +x install.sh
```

看到“安装完成”后，关闭当前终端再重新打开，运行：

```bash
tuneagent
```

**Windows**

双击项目根目录的 `install.bat`。看到“安装完成”后关闭窗口，重新打开 PowerShell 或 CMD，运行：

```bat
tuneagent
```

**macOS**

已预留同样的 Unix 安装脚本，可尝试 `./install.sh`；目前尚未专门测试，课程验收以 Linux / Windows 为准。

安装脚本会优先使用 `uv`，没有就自动准备 `pipx`，只安装命令行需要的 `.[cli]` 依赖。相比原来的 `.[all]`，不会下载 Gradio、pandas、numpy 等大包，首次安装更快、占用更小。

> 安装采用 editable 模式：以后 `git pull` 更新代码会直接生效，不需要重新安装；只有依赖发生变化时才需要再跑一次安装脚本。

### 方式二：一键脚本（不安装全局命令）

- **Linux / macOS**：在项目根目录运行 `bash run.sh`
- **Windows**：双击项目根目录的 `run.bat`

脚本会在项目内创建 `.venv`，安装轻量的 `.[cli]` 依赖，然后直接启动 CLI。适合不想改动系统 PATH 的情况。

### 手动启动（开发调试）

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -e ".[cli]"
python scripts/interactive_cli.py
```

如果需要 Gradio 页面、完整测试或浏览器 Cookie 支持，再安装完整依赖：

```bash
python -m pip install -e ".[all]"
```

如需动态 Python 页面渲染，可安装可选浏览器依赖：

```bash
python -m pip install -e ".[browser]"
python -m playwright install chromium
```

### 配置模型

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
```

默认模型在 `config/llm_models.toml` 中锁定为 `deepseek-flash`，不配置
OpenAI 自动故障切换。API Key 只通过环境变量读取，不写进配置文件。

Tavily 使用官方 Search REST API 的请求和响应格式，但项目直接通过标准库
`urllib` 调用，避免为轻量 CLI 新增 SDK 依赖。设置
`TAVILY_ENABLED=false` 可临时禁用 Tavily；认证失败、额度不足或参数错误
不会重试，只有网络超时和 HTTP 429 会做有限重试。免费账户通常每月有
1,000 credits，basic search 每次消耗 1 credit，实际额度以 Tavily 账户为准。

DeepSeek Search 使用官方独立接口
`POST https://api.deepseek.com/v1/tools/search`，复用 `DEEPSEEK_API_KEY`，
不使用模型服务端联网工具。请求显式设置 `need_content=false`，正文仍由
`web_fetch` 读取；`DEEPSEEK_SEARCH_ENABLED=false` 可禁用，无 Key 时自动跳过。
独立 Search API 的成功且有结果的请求可能计费（官方文档按每 1,000 次成功请求
计价），本项目不宣称其免费。

当前有效搜索 Provider 为 Tavily、DeepSeek Search 和 Bing RSS。两个布尔开关
`TAVILY_ENABLED`、`DEEPSEEK_SEARCH_ENABLED` 接受 `true/false`、`1/0`、
`yes/no`、`on/off`；无 Key 时自动跳过对应 Provider。

不填 Key 也能运行：CLI 会进入离线规则模式，使用本地 Mock 数据和规则解析；在线模型全部失败时，当前请求也会自动回退到离线模式。

## 主要入口

| 入口 | 命令 | 说明 |
| --- | --- | --- |
| 全局 CLI 命令 | `tuneagent` | 运行 `install.sh` / `install.bat` 后，可在任意目录启动交互式 CLI |
| 交互式 CLI | `python scripts/interactive_cli.py` | 主入口，支持模型对话、工具调用、下载确认 |
| 单次命令模式 | `python scripts/run_cli.py '国风 按热度 前15'` | 适合调试和自动化；默认 Mock，加 `--real` 使用网易云公开搜索 |
| 24 小时采集 | `python scripts/run_watch.py --status` | 查看采集状态；`--once` 只抓一轮 |
| Gradio UI | `python scripts/run_ui.py` | 可选，音乐 Mock 搜索 + 真实联网问答（折叠检索过程），默认 `127.0.0.1:7860` |

`run_cli.py` 还可以把清洗结果导出成 JSON，适合验收时展示清洗报告：

```bash
python scripts/run_cli.py '国风 按热度 前15' --export-cleaned data/demo_cleaned.json
```

## 24 小时采集

采集器默认每 30 分钟抓取一次网易云新歌榜，数据写入 `data/tuneagent.db`，日志写入 `logs/watch.log`。

```bash
# 只抓一轮，验证网络和配置
python scripts/run_watch.py --once

# 查看累计轮次、成功/失败、最近新增
python scripts/run_watch.py --status

# 常驻运行
python scripts/run_watch.py
```

采集器会：

- 保存原始榜单 JSON，并按内容哈希去重；
- 解析成歌曲记录，统计无法解析、时长非法、缺失字段；
- 统计免费、VIP/付费、专辑/时长/歌手/费用缺失；
- 与上一轮成功快照对比，记录新上榜、掉榜、排名变化；
- 失败时按 300 秒 → 3600 秒退避，并且不覆盖上一轮成功快照。

配置在 `config/watch.toml`。服务器常驻、systemd、数据库查询和清理方法见 [采集器文档](docs/collector.md)。

## 项目结构

```text
tuneagent/agent        Agent 循环、LLM 客户端、工具执行、事件、自适应检索状态、trace/历史展示辅助
tuneagent/platforms    网易云适配、Mock、真实下载、Cookie、多源网页搜索、网页正文抓取
tuneagent/cleaning     单次搜索的清洗管线与歌曲模型
tuneagent/collector    24 小时采集、跨批次清洗、SQLite、调度
tuneagent/ui           Gradio 音乐搜索与真实联网问答服务
scripts/               启动脚本和命令行工具
tests/                 离线测试与 fixtures
config/                模型列表、采集器配置
docs/                  使用、架构、演示和部署文档

apps/                  ┐
packages/              ├─ 早期 Cordis / TypeScript 架构参考，不参与主流程
profiles/              ┘
```

运行时会生成 `data/`、`logs/`、`downloads/` 等目录，运行数据已在 `.gitignore` 中排除。

## 与 DeepSeek Harness 骨架的关系

最初按照老师建议，用 DeepSeek Harness / Cordis 的插件化分层搭了一套 TypeScript 骨架：

```text
apps/cli
packages/core/{contracts,llm,tools,session,agent-loop}
packages/llm/llm-deepseek
packages/fs/{fs,fs-local,tool-fs}
packages/web/{web,web-search-http,web-fetch-http,tool-web}
packages/bundle/minimal
profiles/minimal
```

这套骨架保留了“能力接口 / provider / consumer / agent loop”的分层思想，但大部分插件仍是 `not implemented`。后续接入网易云公开接口、清洗、下载、CLI、Gradio 和 24 小时采集时，主体实现落在了 Python `tuneagent/` 中。

两边的概念对应关系：

| 初始骨架概念 | 实际 Python 实现 |
| --- | --- |
| Agent Loop | `tuneagent/agent/engine.py` |
| LLM Provider | `tuneagent/agent/llm_client.py` |
| Tool Registry | `tuneagent/agent/tool_executor.py`（含 `search_music`、`check_song_access`、`web_search`、`web_fetch`、`download_song`） |
| Web Provider | `tuneagent/platforms/web_search.py` 和 `tuneagent/platforms/web_fetch.py` |
| 平台适配 | `tuneagent/platforms/netease.py` |
| 清洗管线 | `tuneagent/cleaning/pipeline.py` |
| 运行配置 | `run.sh` / `run.bat` / `scripts/*.py` |

TS 骨架不参与 `run.sh` 和 `run_watch.py` 的主流程；`apps/cli` 中保留了一个可选桥接壳，可以转调 Python 单次命令模式，但需要额外安装 `pnpm`。当前尚未拿到课程“必须使用 TypeScript/Cordis”的书面口径，因此中期先以已完成的 Python Agent 闭环为准，TS 部分作为“初始架构设计”的说明材料。如果老师确认 Cordis/TypeScript 是硬性验收项，再单独实现 TypeScript 最小纵向切片，不再维护两套完整产品。

更完整的模块图和数据流见 [架构文档](docs/architecture.md)。

## 测试

测试需要完整依赖（含 Gradio、pytest 等）；如果当前环境只装过 `.[cli]`，先补装：

```bash
python -m pip install -e ".[all]"
python -m pytest -q
```

当前全量离线测试 **231 个通过**，覆盖 Agent 回退、意图门、答案 grounding、安全历史裁剪、HTTP 400 重建重试、自适应检索预算（超过旧 2 次限制继续、连续无新增停止、硬上限有限回答、并行调用去重）、RRF 融合、时效与权威重排、Tavily/DeepSeek/Bing Provider 状态、模糊查询规划、成功空结果与失败区分、搜索→抓取→回答、媒体提取与 HEAD 验证、可选 Playwright、紧凑步骤与 `/trace <n>`、`/history` 展示、Gradio 折叠过程、收费标签与权限筛选、多首下载、网页解析与 SSRF 边界、网易云适配、清洗管线、Cookie、下载、UI 服务、24 小时采集与调度。测试使用本地 fixtures、Fake HTTP 响应和临时 SQLite，不会访问真实网络。

评测问题清单在 `tests/fixtures/web_eval_cases.json`，用于在线验收时逐条记录实际
Provider 状态、调用次数、停止原因和引用；该清单不会被全量离线测试联网执行。
基线结果见 [`docs/eval-baseline.md`](docs/eval-baseline.md)。
媒体专项结果见 [`docs/eval-media.md`](docs/eval-media.md)。
RRF 独立与累计对比见 [`docs/eval-search-rrf.md`](docs/eval-search-rrf.md)。

可重复的网页工具验收命令：

```bash
python -m pytest -q tests/test_web_fetch.py tests/test_agent_engine.py \
  tests/test_adaptive_web_research.py tests/test_deepseek_search.py \
  tests/test_session_view.py tests/test_ui_service.py
```

真实在线验收请启动 `tuneagent`，输入一个要求搜索最新公开资料、读取原文并附来源的问题。在线成功记录应包含实际工具调用顺序和来源链接；离线测试通过只能证明解析和流程，不应当作实时搜索结果。

## 文档

- [交互式 CLI](docs/interactive-cli.md)
- [真实下载与 Cookie](docs/real-download.md)
- [Cookie 获取指南](docs/cookie_guide.md)
- [24 小时采集器](docs/collector.md)
- [架构说明](docs/architecture.md)
- [中期验收演示清单](docs/midterm-demo.md)

## 合规说明

- 采集器只保存公开榜单的歌曲元数据，不下载音频。
- 真实下载需要用户自己的网易云 Cookie，只允许下载账号有权访问的内容；不绕过 VIP、地区、版权或 DRM 限制。
- 下载的音频和 Cookie 不应提交到 Git，也不应对外分发。
- 项目仅用于课程学习与演示，请遵守网易云服务条款和当地版权法律。
