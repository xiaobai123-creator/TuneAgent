# TuneAgent Architecture

本文描述当前**实际运行**的 Python 架构，以及它与早期 Cordis / TypeScript 骨架的关系。

## 1. 设计目标

TuneAgent 要解决两件事：

1. **交互式任务**：用户用自然语言提出音乐搜索、联网查询或下载请求，Agent 调用工具完成，并给出可解释的清洗结果。
2. **无人值守任务**：每 30 分钟抓取一次网易云新歌榜，持久化原始数据和清洗结果，比较相邻批次的榜位变化。

设计上尽量保持“展示层”和“核心逻辑”分离：`tuneagent/agent` 不依赖 Rich、prompt_toolkit 或 Gradio；CLI 和 Web UI 只是消费 `AgentEvent` 的不同外壳。

## 2. 总览

```text
入口层
  run.sh / run.bat ──> scripts/interactive_cli.py
  scripts/run_ui.py ─> tuneagent/ui/service.py
  scripts/run_cli.py
  scripts/run_watch.py ─> tuneagent/collector/scheduler.py

交互式链路
  scripts/interactive_cli.py
        │
        v
  AgentEngine ──> LLMClient（DeepSeek 主模型 / OpenAI 兼容备用）
        │                 │
        │                 └─ 无 Key 或全部失败时：离线规则解析
        v
  MusicToolExecutor
        ├─> NeteaseAdapter / MockNeteaseAdapter
        ├─> platforms/web_search.py（Tavily + Bing + DuckDuckGo 融合）
        ├─> platforms/web_fetch.py（HTTP(S) 正文读取与安全校验）
        └─> RealNeteaseDownloader（可选，Cookie + 用户确认）
        │
        v
  CleaningPipeline（去重、收费分类、显式筛选、排序回退）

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
| `tuneagent/agent/engine.py` | Agent 多轮循环：组织消息、调用模型、执行工具、发出事件；在线失败时回退离线规则 |
| `tuneagent/agent/llm_client.py` | OpenAI 兼容客户端，模型列表、主备切换、工具调用解析 |
| `tuneagent/agent/tool_executor.py` | 工具定义、参数校验、音乐搜索/网页搜索/正文抓取/下载执行 |
| `tuneagent/agent/events.py` | 与展示层无关的事件对象（文本、工具开始/结束、错误等） |
| `tuneagent/agent/intent_parser.py` | 离线规则解析，例如“国风 按热度 前15” |
| `tuneagent/platforms/netease.py` | 网易云公开搜索接口适配 |
| `tuneagent/platforms/mock.py` | 本地 fixture 适配器，供离线演示和测试 |
| `tuneagent/platforms/real_download.py` | 账号标准音质权限检测、受控下载、原子写入、SHA-256 清单 |
| `tuneagent/platforms/web_search.py` | 并发融合 Tavily、Bing RSS 与 DuckDuckGo HTML，规范化 URL、去重并标注来源 |
| `tuneagent/platforms/web_fetch.py` | 抓取公开静态网页，校验 URL/DNS/重定向，提取标题和可见正文 |
| `tuneagent/cleaning/models.py` | 平台无关的 `Song` 模型 |
| `tuneagent/cleaning/pipeline.py` | 去重、免费/VIP/付费统计、all/free/playable 筛选和清洗报告 |
| `tuneagent/collector/chart.py` | 网易云榜单抓取与解析 |
| `tuneagent/collector/cleaning.py` | 采集批次清洗：去重、非法时长、缺失字段、可用/VIP 统计 |
| `tuneagent/collector/store.py` | SQLite schema、运行记录、原始数据、歌曲、快照、状态 |
| `tuneagent/collector/runner.py` | 单轮采集：抓取 → 保存原始 → 解析 → 清洗 → 对比 → 入库 |
| `tuneagent/collector/scheduler.py` | 固定间隔运行、失败指数退避、优雅停止 |
| `tuneagent/ui/service.py` | Gradio 搜索服务，目前使用离线 Mock 平台 |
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

**Web UI**：`scripts/run_ui.py` 复用 `tuneagent/ui/service.py`，目前只提供 Mock 平台，用于展示搜索、去重和清洗漏斗，不承担真实下载。

## 5. 网页搜索与正文抓取

需要实时公开资料时，Agent 使用标准 OpenAI 工具调用完成两段式链路：

1. 配置 `TAVILY_API_KEY` 时，`web_search(query, max_results)` 并发查询 Tavily Search、Bing RSS 和 DuckDuckGo HTML；没有 Key 或 `TAVILY_ENABLED=false` 时只查询后两者；
2. 各后端有独立超时和有限重试。Tavily 的 401/400/432/433 属于不可重试错误，网络超时和 429 最多重试一次；
3. 结果 URL 统一协议与主机大小写、默认端口、末尾斜杠，移除常见跟踪参数，再按 URL 去重；Tavily 有 score 时按其自身分数优先，Bing 和 DuckDuckGo 交错补足；
4. 每条结果保留真实 `source`，同一 URL 的其他来源记录在 `sources`；不同 Provider 的分数不互相比较；
5. 模型获得标题、URL、摘要、发布时间和来源，需要正文依据时选 URL 调用 `web_fetch(url, max_chars)`；
6. 抓取工具校验地址和 DNS 后发出 HTTP(S) 请求，提取页面标题和可见正文；
7. 结构化正文以 `tool` 消息回传模型，模型据此回答并保留来源链接。

Web 工具循环默认最多 6 轮；每轮对话一般最多 2 次搜索和 2 次抓取。
同一 URL 不会重复抓取，工具预算耗尽后利用已有摘要给出有限回答并说明
“未读取正文”，而不是只报告循环超限。

`web_fetch` 的边界：

- 只接受 `http/https`，不接受 URL 内嵌用户名或密码；
- 请求前及每次重定向前解析 DNS，拒绝回环、私网、链路本地、组播、保留地址和云元数据地址；
- 限制重定向次数、请求超时、响应字节数和最终正文长度；
- 只接受文本、HTML、JSON 和 XML 类内容，不把 PDF 或未知二进制当作正文；
- 用标准库 `HTMLParser` 去除 `script/style/noscript`，不执行网页中的命令；
- 不做 JavaScript 渲染、登录、Cookie 注入或私有资源访问。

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
| LLM Provider | `LLMClient` | DeepSeek 主模型 + OpenAI 兼容备用 |
| Tool Registry | `MusicToolExecutor` | `search_music`、`check_song_access`、`web_search`、`web_fetch`、`download_song` |
| Web Provider | `platforms/web_search.py`、`platforms/web_fetch.py` | Bing + DuckDuckGo 融合搜索与 HTTP(S) 正文读取 |
| 平台适配 | `platforms/netease.py` | 网易云公开搜索 |
| 清洗 | `cleaning/pipeline.py` | 去重、收费分类、all/free/playable 筛选、排序回退 |
| Bundle / Profile | `run.sh` / `run.bat` / `scripts` | 简化为脚本入口 |

TS 骨架中的 `apps/cli` 保留了一个可选桥接壳，可以转调 Python 单次命令模式；主体 CLI、UI 和采集器都不依赖 Node 或 pnpm。仓库内目前没有老师或课程仓库明确要求“必须使用 TypeScript/Cordis”的依据，因此中期先以 Python 入口完成功能验收，TS 骨架作为“初始架构设计”的说明材料。若后续确认 Cordis 是硬性要求，再实现不桥接 Python 的最小纵向切片。

## 9. 测试策略

测试目标是把网络和模型 API 都隔离掉：

- `tests/test_agent_engine.py`：工具循环、搜索→抓取→回答、模型失败、离线回退、事件；
- `tests/test_cleaning_pipeline.py`：去重、收费分类、免费筛选、排序回退；
- `tests/test_music_permissions.py`：收费标签、playable 权限场景、权限工具和多首下载；
- `tests/test_collector.py`：榜单解析、清洗指标、SQLite、增量对比、重试、调度；
- `tests/test_netease_adapter.py` / `test_mock_adapter.py`：平台适配；
- `tests/test_real_download.py`：Cookie、下载边界、原子写入；
- `tests/test_web_search.py`：Bing RSS 解析和链接校验；
- `tests/test_web_search_fusion.py`：双后端并发、URL 去重、来源标注、单源降级和全部失败；
- `tests/test_web_fetch.py`：标题/正文提取、脚本剔除、截断、HTTP/JSON 错误、协议和私网防护；
- `tests/test_ui_service.py`：Gradio 服务的清洗报告。

运行：

```bash
python -m pytest -q
```

当前 124 个测试通过，全部使用本地 fixtures、Fake HTTP 响应、Mock 适配器、Fake 数据源和临时 SQLite。

## 10. 设计取舍与限制

- **只接入网易云一个平台**：课程项目优先做深一条链路，而不是铺很多平台。
- **公开接口可能变化**：采集器有超时、重试和退避，但不能保证接口永远可用；失败会保留上一轮成功快照。
- **UI 只演示 Mock 数据**：真实搜索和下载以交互式 CLI 为主，避免在浏览器里暴露 Cookie 或下载权限。
- **抓取不执行 JavaScript**：只面向公开静态页面，复杂客户端渲染页面可能只能得到空正文或有限正文；工具会如实返回空正文。
- **下载只支持标准音质 MP3**：不做 VIP/版权绕过，不做批量下载。
- **采集器只存元数据**：不下载音频；原始 JSON 约 330 KB/轮，长期运行时可按文档清理旧原始数据。
- **对话状态在进程内**：CLI 只持久化输入历史，退出后不保留完整会话；采集数据则持久化在 SQLite。
- **排序指标有回退**：网易云公开接口不提供播放/点赞/收藏量，相关排序使用歌曲 ID 降序，并在报告中明确说明，不假装是真实热度。
- **TS 骨架不是生产代码**：它用于说明初始架构，当前主流程不需要 Node/pnpm。

## 11. 后续演进

优先级从高到低：

1. **确认 DSH 口径**：向老师确认是否强制 TypeScript/Cordis、插件名、最小工具和启动命令。
2. **P1 功能**：增加关键词/其他榜单采集源、Gradio 历史页、Agent 查询采集历史的工具、CSV/JSON 导出。
3. **架构收敛**：若 Cordis 是硬性要求，用约三周完成最小纵向切片；否则保留 Python 主实现并归档未使用的 TS 骨架。

相关文档：[README](../README.md)、[采集器](collector.md)、[交互式 CLI](interactive-cli.md)、[真实下载](real-download.md)、[中期演示清单](midterm-demo.md)。
