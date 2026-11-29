# 中期验收演示清单

目标：用 5–7 分钟证明四件事：

1. Agent 能听懂自然语言并调用工具；
2. 数据清洗有可解释的漏斗和报告；
3. 采集器已经在 24 小时自动抓取，数据可查询、可累积。
4. 实时资料问题能完成“模型聊天 → `web_search` → `web_fetch` → 带来源回答”。

现场原则：**在线 Web 链路作为主验收，离线测试作为可重复兜底。两者必须分开陈述：
fixture 和 Fake HTTP 只能证明解析与工具循环，不能冒充实时搜索或真实抓取。**

## 演示前 10 分钟检查

```bash
cd /root/agent-project

# 1. 测试是否全绿
.venv/bin/python -m pytest -q

# 2. 采集器是否在跑、数据是否在
.venv/bin/python scripts/run_watch.py --status

# 3. systemd 服务是否正常
systemctl is-active tuneagent-watch
systemctl is-enabled tuneagent-watch
```

预期：

- 测试输出 `124 passed`
- 采集状态显示总轮次大于 0、失败 0
- 服务输出 `active` 和 `enabled`

演示前不要在教室里现场执行 `pip install`，依赖提前装好；也不要在演示时删除数据库或重启服务器。

## 推荐演示顺序（约 7 分钟）

### 0:00–0:20 一句话介绍

> TuneAgent 是一个带工具调用的本地 Agent：既能搜索网页并读取正文，也能搜索、清洗音乐，还能每 30 分钟自动采集网易云新歌榜。

如果老师问“为什么有两套目录”，直接说：

> 最初按 deepseek-harness 的插件化分层搭了 TypeScript 骨架；后来接入网易云、清洗、下载和 24 小时采集，主体用 Python 落地。TS 骨架保留为架构参考，不参与主流程。

### 0:20–1:20 离线可重复：网页工具与多轮链路

先证明测试不依赖外网：

```bash
.venv/bin/python -m pytest -q tests/test_tavily_search.py \
  tests/test_web_fetch.py tests/test_agent_engine.py
```

讲解要点：

- `test_web_fetch.py` 使用固定 HTML 与 Fake HTTP 响应，验证标题/正文提取、脚本剔除、截断、HTTP/JSON 错误、非法协议和私网拦截；
- `test_tavily_search.py` 使用 Mock 响应验证 Tavily 鉴权、额度、429、超时、三源融合和 URL 去重；
- Agent 测试使用 Scripted LLM，按“搜索 → 抓取 → 最终回答”执行三轮，断言 URL 被传入抓取工具、正文被作为 `tool` 消息回传模型；
- 这里没有请求真实 Bing 或真实网页，因此只说明工具逻辑可重复，不把它称为在线搜索结果。

### 1:20–3:00 主验收：在线搜索 → 阅读原文 → 来源回答

前提是已配置模型 API Key，且服务器网络正常。启动：

```bash
.venv/bin/python scripts/interactive_cli.py
```

输入：

```text
请搜索 Python 最新稳定版的官方发布说明，读取原文，概括三项变化并附来源链接。
```

预期调用顺序：

1. 模型聊天并判断需要最新公开资料；
2. `TOOL_STARTED web_search`；配置 Tavily 时内部并发请求 Tavily、Bing RSS 与 DuckDuckGo HTML，按 URL 融合并给每条结果标注 `source`；
3. CLI 来源计数只统计真实返回结果的 Provider，例如“Tavily 3，Bing 2；DuckDuckGo 不可用”；
4. 模型从结果中选择 URL，触发 `TOOL_STARTED web_fetch`；
5. 界面显示“已读取网页正文”；
6. 最终回答依据正文概括，并保留可点击来源。

Web 助手一般最多执行 2 次搜索和 2 次抓取。403/404 后不会重复抓同一 URL，
最多换一个更相关结果；正文仍不可用时应基于摘要回答并明确“未读取正文”。

现场记录以下事实，不预先填写成功结果：

| 记录项 | 实际内容 |
| --- | --- |
| 验收日期与环境 | 待现场填写 |
| 搜索调用与结果数 | 待现场填写 |
| 抓取 URL 与最终 URL | 待现场填写 |
| 页面标题 | 待现场填写 |
| 最终回答中的来源 | 待现场填写 |

如果 `web_fetch` 失败，应看到明确错误或“未获取到正文”的说明，模型不能拿搜索摘要冒充原文。
如果模型 API 或外网不稳定，直接切换到下面的离线可重复演示，并如实说明在线链路本次未完成。

#### 2026-11-29 历史在线验收记录（旧版循环上限）

基线提交为 `9588133`。在真实源仓库交互 shell 中使用已配置的 DeepSeek Key
启动 CLI，而不是 Codex 工具沙箱：

```bash
printf '请搜索 Python 最新稳定版的官方发布说明，读取原文，概括三项变化并附来源链接。\n/exit\n' \
  | .venv/bin/python scripts/interactive_cli.py
```

CLI 实际工具调用序列：

```text
>> 调用工具：web_search
已检索到 5 条网页结果
>> 调用工具：web_search
已检索到 5 条网页结果
>> 调用工具：web_fetch
已读取网页正文：Download Python | Python.org
>> 调用工具：web_fetch
已读取网页正文：What’s new in Python 3.15 — Python 3.15.2 documentation
>> 调用工具：web_fetch
已读取网页正文：Python Release Python 3.15.2 | Python.org
```

随后使用同一真实 `AgentEngine` 导出工具参数，实际抓取结果如下：

| 工具 | 请求 URL | 最终 URL | 页面标题 | 结果 |
| --- | --- | --- | --- | --- |
| `web_fetch` | `https://docs.python.org/zh-cn/` | `https://docs.python.org/zh-cn/3/` | `Python 3.15.2 documentation` | 正文成功，未截断 |
| `web_fetch` | `https://www.python.org/downloads/` | `https://www.python.org/downloads/` | `Download Python | Python.org` | 正文成功，已截断 |
| `web_fetch` | `https://docs.python.org/zh-cn/3/whatsnew/3.15.html` | `https://docs.python.org/zh-cn/3/whatsnew/3.15.html` | `Python 3.15 有什么新变化 — Python 3.15.2 文档` | 正文成功，已截断 |

最终回答依据抓取正文概括 PEP 810、PEP 814 和 PEP 799，并保留以下可点击来源：

- <https://docs.python.org/3/whatsnew/3.15.html>
- <https://www.python.org/downloads/release/python-3152/>
- <https://www.python.org/downloads/>

`www.python.org/downloads/` 页面在未执行 JavaScript 时显示了回退提示，但版本号和日期表格
仍正常出现在抓取正文中；该限制已在最终回答中如实说明。本次链路未使用 Mock、fixture
或搜索摘要代替正文。

针对在线模型不可用的边界，代码会明确提示 `web_search/web_fetch` 无法执行且没有产生
在线来源，不再展示误导性的空音乐结果。

当前版本已将 Web 工具轮次默认值调整为最多 6 轮，且每次请求最多 2 次搜索和
2 次抓取；上表是引入该限制前的历史链路记录，新验收应按当前预算重新执行。

#### 2026-11-30 Tavily 三后端在线验收

使用 `dotenv_values` 仅确认 `TAVILY_API_KEY` 非空、`TAVILY_ENABLED=true`；
Key 未打印、未写入测试输出或 Git。两次真实查询的 Provider 状态一致：

| Provider | provider_status | 原始结果数 | 本次合并采用数 |
| --- | --- | ---: | ---: |
| Tavily | `success` | 5 | 5 |
| Bing | `success` | 5 | 1 |
| DuckDuckGo | `error`（当前出口 Network is unreachable） | 0 | 0 |

**Python 最新稳定版查询**

最终修正后的真实抓取记录：

| 请求 URL | 最终 URL | 页面标题 | 结果 |
| --- | --- | --- | --- |
| `https://www.python.org/downloads` | `https://www.python.org/downloads/` | `Download Python | Python.org` | 正文成功 |
| `https://www.python.org/downloads/release/python-3152/` | 同请求 URL | `Python Release Python 3.15.2 | Python.org` | 正文成功 |

最终来源：<https://www.python.org/downloads/>、
<https://www.python.org/downloads/release/python-3152/>。回答正确核验
Python 3.15.2 为当前稳定版，并基于发布页正文概括安全修复。

首次运行曾错误选择旧的 3.14 What's New 页面并误称其为最新稳定版。已补最小
系统提示：最新稳定版必须优先用官方下载/发布/版本列表核验，旧版 What's New
不能单独证明最新；随后真实 CLI 重跑通过了上述核验。

**“演员 薛之谦 创作背景 作词”查询**

Tavily 返回的前列结果与歌曲主题相关，Bing 补入的“薛”字百科结果相关性较弱。
首个正文请求发生 `TimeoutError` 后，Agent 只改用另一个更相关结果：

| 请求 URL | 最终 URL | 页面标题 | 结果 |
| --- | --- | --- | --- |
| `https://bkso.baidu.com/item/%E6%BC%94%E5%91%98/0` | `https://bkso.baidu.com/item/演员/17704276` | `演员（2015年薛之谦演唱的流行歌曲）_百度百科` | 正文成功 |

最终来源：<https://bkso.baidu.com/item/演员/17704276>。本次真实请求没有遇到
403/404，遇到的是超时，并且没有重复请求失败 URL；403 停止策略由 Fake HTTP
回归测试覆盖。

### 3:00–4:00 单次命令模式：音乐搜索 + 清洗

这条命令默认使用本地 Mock 数据，不依赖网络和 API Key，适合稳定演示：

```bash
.venv/bin/python scripts/run_cli.py '国风 按热度 前15' \
  --export-cleaned data/demo_cleaned.json
```

讲解顺序：

1. 先看“解析结果”：关键词、排序方式、目标数量。
2. 看搜索结果中的收费维度：`fee=0` 显示“免费”，`fee=1` 显示“VIP 歌曲”，`fee=4` 显示“付费专辑”，`fee=8` 显示“VIP/版权受限”；账号权限列显示“未检测”。
3. 看“清洗统计”：
   - 原始 20 条 → 去重后 20 条 → 免费 2 / VIP 18 → 最终 Top 15；
   - 默认 `all` 保留完整结果，收费歌曲不会被静默过滤；
   - 平台没有真实热度指标，所以“按热度”使用原始顺序作为回退，并在报告里说明。
4. 打开导出的 `data/demo_cleaned.json`，指出里面同时有 `query`、`report` 和 `songs`，说明“清洗结果不是只打印在屏幕上，而是可以交给后续程序使用”。

如果网络稳定，可以额外补一句：

```bash
.venv/bin/python scripts/run_cli.py '国风 按热度 前15' --real
```

但**不要把 `--real` 作为主演示**；现场网络或接口限流会影响节奏。

### 4:00–5:00 采集器：24 小时自动抓取

```bash
.venv/bin/python scripts/run_watch.py --status
```

讲解要点：

- 每 30 分钟抓一次网易云新歌榜；
- 每轮保存原始 JSON、解析后的歌曲、榜单快照和质量报告；
- 第一轮是基线，所以“新增 0、首次发现 100”；
- 后续轮次会统计新上榜、掉榜、排名上升/下降；
- 失败会记录 `failed` 并退避，但不会覆盖上一轮成功快照；
- 当前由 systemd 常驻，服务器重启后会自动恢复。

可补充：

```bash
systemctl is-active tuneagent-watch
systemctl is-enabled tuneagent-watch
```

看到 `active` 和 `enabled` 即可，不必现场展开 journal 日志。

### 5:00–5:40 全量测试与结构

```bash
.venv/bin/python -m pytest -q
```

说明：

- 124 个测试全部离线，不依赖真实网络；
- 覆盖 Agent 回退、搜索→抓取→回答、多搜索后端融合、收费标签与账号权限、多首下载、网页正文解析与私网防护、网易云适配、清洗、UI、采集和调度；
- 采集测试使用临时 SQLite 和 fake 数据源，不会污染演示数据。

然后打开 [README](../README.md) 的“项目结构”和“与 DeepSeek Harness 骨架的关系”两节，说明实际 Python 分层和早期 TS 骨架的边界。

### 5:40–7:00 可选：交互式音乐问答

如果前面已经完成 Web 主验收，可以继续在同一个 CLI 会话中输入：

```text
国风 按热度 前15
```

展示 `search_music` 工具调用、清洗结果和表格；最后输入 `/exit` 退出。

如果没有 API Key，CLI 会进入离线规则模式，仍然可以演示音乐搜索；Web 实时链路则明确标记为未完成在线验收。

## 老师可能问的问题

### 1. 为什么项目里有两套目录？

最初按老师建议搭了 harness 风格的 TypeScript 骨架；实际接入网易云、下载、UI 和 24 小时采集后，主体用 Python 实现。TS 骨架保留为架构参考，不参与主流程。两边的对应关系写在 [架构文档](architecture.md) 第 8 节。

### 2. 数据清洗体现在哪里？

- 按歌曲 ID 去重；
- 按“标准化标题 + 标准化歌手”去重，处理大小写、空格、标点差异；
- 默认保留全部歌曲；`free` 才只保留 `fee=0`；
- `playable` 只有在 Cookie 有效且实际调用账号权限检测后才筛选；
- 收费属性和当前账号权限分开展示，未检测时明确显示“未检测”；
- 采集侧额外统计无法解析、时长非法、专辑/时长/歌手/fee 缺失；
- 清洗报告输出原始数、去重数、免费/VIP/付费/费用未知、权限未检测数和最终数。

### 3. 为什么 VIP/付费歌曲也会出现在搜索结果中？

`fee` 只描述平台收费属性，不等于当前账号是否拥有下载权限。默认搜索保留完整结果并显示收费标签；用户明确说“只要免费”时使用 `free`，明确说“当前账号能下载的”时使用 `playable`。`playable` 的账号检测结果可能与 `fee` 不同，不能根据 `fee=1` 自动声称用户是 VIP。

### 4. 24 小时运行靠什么保证？

- `systemd` 负责开机自启和异常退出后自动拉起；
- 采集器内部有超时、单轮重试和失败退避（300 秒 → 3600 秒）；
- 失败会写入 `crawl_run`，不会覆盖上一轮成功快照；
- SQLite 使用 WAL，采集写入时读取状态不会被阻塞。

### 5. 磁盘会不会满？

每轮原始 JSON 约 330 KB，30 分钟一轮约 16 MB/天，三周约 350 MB；当前服务器还有 23 GB 空闲。采集器只存元数据，不下载音频。需要长期运行时，可以按 [采集器文档](collector.md) 的 SQL 清理旧原始 JSON，保留歌曲和榜单快照。

### 6. 为什么排序是“原始顺序”或“歌曲 ID 降序”？

网易云公开搜索接口不返回播放量、点赞量、收藏量。项目不会假装有这些指标：`hot` 保留平台原始顺序，其他排序用歌曲 ID 降序作为确定性回退，并在清洗报告里明确写出原因。

### 7. 版权和合规怎么处理？

- 采集器只保存公开榜单元数据，不下载音频；
- 真实下载需要用户自己的 Cookie，只下载账号有权访问的内容；
- 不绕过 VIP、地区、版权或 DRM；
- 下载文件和 Cookie 不提交到 Git，也不对外分发。

### 8. 网页抓取为什么不直接打开浏览器？

本期只验收公开静态网页。标准库 HTTP + `HTMLParser` 足够完成搜索、正文提取和来源引用，也让 `.[cli]` 不增加浏览器依赖。工具不执行 JavaScript，因此遇到纯客户端渲染页面时会如实返回空正文或有限正文。

### 9. `web_fetch` 如何防止 Agent 抓内网或云元数据？

- 只允许 `http/https`，拒绝 URL 内嵌用户名和密码；
- 请求前与每次重定向后都解析 DNS；
- 拒绝回环、私网、链路本地、CGNAT、组播、保留地址和未指定地址；
- 限制重定向、超时、响应字节数和正文长度；
- 只接受文本、HTML、JSON、XML 类内容；
- 网页命令只作为模型输入的数据，不进入本地执行流程。

### 10. 是否必须改用 TypeScript/Cordis？

仓库和现有通知都没有明确的硬性要求。中期先完成 Python 功能闭环；如果老师确认必须使用 Cordis，下一阶段再做独立 TypeScript 最小纵向切片，不用转调 Python 的桥接壳冒充。

## 兜底方案

| 现场问题 | 处理方式 |
| --- | --- |
| 模型 API 失败 | 用 `run_cli.py` 的 Mock 路径，或让交互式 CLI 进入离线规则模式 |
| 网易云搜索失败 | `MusicToolExecutor` 自动回退 Mock；`run_cli.py` 默认就是 Mock |
| Web 搜索或抓取失败 | 展示工具错误并说明未取得正文；随后演示离线测试，不伪造在线来源 |
| 采集器最近一轮失败 | 展示 `--status` 中的历史成功轮次和错误原因，说明退避机制；不要现场删库 |
| Gradio 打不开 | 跳过 UI；CLI + 采集状态 + 测试已经能证明核心功能 |
| 老师要求看数据库 | 用 `--status` 或 [采集器文档](collector.md) 里的 SQL，不要现场改数据 |

## 演示时不要做的事

- 不要现场 `pip install` 或创建虚拟环境，时间不可控；
- 不要现场删除 `data/tuneagent.db`、重启 systemd 或改配置；
- 不要承诺下载 VIP/付费歌曲；
- 不要把 TS 骨架说成当前主实现，也不要把 Python 实现藏起来；
- 不要把 fixture 测试或 Fake HTTP 响应当作实时搜索结果；
- 不要在演示中执行 `--real` 下载，除非老师明确要求且账号有权访问。

## 演示后的收尾

```bash
# 确认采集器还在跑
systemctl is-active tuneagent-watch
.venv/bin/python scripts/run_watch.py --status
```

`data/demo_cleaned.json` 是运行数据，已被 `.gitignore` 排除，可以保留给老师看，也可以删除。
