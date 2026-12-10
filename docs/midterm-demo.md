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

- 测试输出 `149 passed`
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
  tests/test_deepseek_search.py tests/test_adaptive_web_research.py \
  tests/test_web_fetch.py tests/test_agent_engine.py
```

讲解要点：

- `test_web_fetch.py` 使用固定 HTML 与 Fake HTTP 响应，验证标题/正文提取、脚本剔除、截断、HTTP/JSON 错误、非法协议和私网拦截；
- `test_tavily_search.py` 使用 Mock 响应验证 Tavily 鉴权、额度、429、超时、多源融合和 URL 去重；
- `test_deepseek_search.py` 验证 DeepSeek 独立 Search API 的 `need_content=false`、字段映射、空结果、401/402/403/429/超时/网络、无 Key 与禁用；
- `test_adaptive_web_research.py` 验证超过旧 2 次限制仍可继续、并行调用去重、连续无新增停止、硬上限只额外调用一次模型、最终摘要兜底；
- Agent 测试使用 Scripted LLM，按“搜索 → 抓取 → 最终回答”执行三轮，断言 URL 被传入抓取工具、正文被作为 `tool` 消息回传模型；
- 这里没有请求真实 Bing、DeepSeek 或真实网页，因此只说明工具逻辑可重复，不把它称为在线搜索结果。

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
2. `TOOL_STARTED web_search`；有可用 Key 时内部并行请求 Tavily、DeepSeek Search 与 Bing RSS，按 URL 融合并给每条结果标注 `source`；
3. CLI 默认一行显示一个检索步骤，只展示动作和成功/失败状态，不打印 Provider 计数和候选 URL；
4. 模型从结果中选择 URL，触发 `TOOL_STARTED web_fetch`；
5. 本轮结束后先显示摘要，例如“检索完成：阅读 2 篇正文 · 用时 18 秒”；`/trace` 可查看完整实际搜索词、来源、页面标题和链接、成功/失败/超时及停止原因，`/trace 3` 只看第 3 步；
6. 最终回答在独立 Panel 中显示，并保留可点击来源；`/history` 查看最近 15 组问答。

检索预算由模型根据证据判断，前 2 次搜索/抓取只是提示。系统只保留安全上限：
12 轮、6 次搜索、6 次抓取、约 90 秒；相同查询/URL 不重复，连续两次没有
新增唯一来源或有效正文时停止。达到上限或连续无新增后只额外调用一次模型整理
有限回答；若该次仍返回工具调用，直接使用已有结果摘要。最终回答必须区分
“已读正文”和“仅搜索摘要”，不能把失败或空正文说成成功。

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

当前版本使用自适应预算：工具轮次最多 12、搜索最多 6 次、抓取最多 6 次、
单轮约 90 秒；上表是引入自适应预算前的历史链路记录，新验收应按当前预算重新执行。

#### 2026-11-30 Tavily 三后端在线验收

使用 `dotenv_values` 仅确认 `TAVILY_API_KEY` 非空、`TAVILY_ENABLED=true`；
Key 未打印、未写入测试输出或 Git。两次真实查询的 Provider 状态一致：

| Provider | provider_status | 原始结果数 | 本次合并采用数 |
| --- | --- | ---: | ---: |
| Tavily | `success` | 5 | 5 |
| Bing | `success` | 5 | 1 |
| DuckDuckGo | `error`（当前出口 Network is unreachable） | 0 | 0 |

> 历史 Provider，已移除：DuckDuckGo 已从当前代码和配置中删除；下表仅保留当时的真实记录。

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

#### 2026-12-01 自适应预算与三 Provider 在线验收

环境：`.env` 中 `DEEPSEEK_API_KEY`、`TAVILY_API_KEY` 非空，
`DEEPSEEK_SEARCH_ENABLED=true`，`TAVILY_ENABLED=true`。以下记录只说明 Key
存在，未打印、未写入日志或 Git。本机网络下 Tavily、DeepSeek Search、Bing
均返回 `success`；DuckDuckGo 当时为 `disabled`（历史 Provider，已移除）。

| # | 实际查询 | Provider 状态 | 搜索/抓取 | 有效正文 | 耗时 | 停止原因 |
| --- | --- | --- | ---: | ---: | ---: | --- |
| 1 | 请搜索 Python 最新稳定版的官方发布说明，读取原文，概括三项变化并附来源链接。 | Tavily 6；DeepSeek 6；Bing 6；DDG 历史已移除 | 2 / 2 | 2 | 21.8s | 模型判断证据足够 |
| 2 | 大学生常说的大结果这个说法的溯源 | Tavily 8/8/6；DeepSeek 8/8/6；Bing 8/8/6；DDG 历史已移除 | 3 / 2 | 2 | 18.0s | 模型判断证据足够 |
| 3 | 找一篇最早报道“大结果”这个说法的原始文章或一手采访，读取原文，不要只用百科或二手摘要。 | 每轮 Tavily 10；DeepSeek 10；Bing 10；DDG 历史已移除 | 4 / 3 | 3 | 22.8s | 模型判断证据足够 |
| 4 | 查找 2026 年 11 月教育部本科专业备案和审批结果通知；如果没有，请给出最近一份官方通知并读取原文。 | 首轮 Tavily 8/DeepSeek 7/Bing 8，次轮 8/8/8；DDG 历史已移除 | 2 / 3 | 3 | 13.8s | 模型判断证据足够 |

**第 1 组：Python 最新稳定版**

首次搜索候选混入了第三方版本汇总（`teczpert.com`）和历史发布页；模型没有把它们
当作依据，而是读取以下官方页面正文：

- <https://www.python.org/downloads/>：版本号、发布日期和下载入口；
- <https://docs.python.org/3/whatsnew/3.15.html>：3.15 的 What's New 原文。

最终回答明确写出 Python 3.15.2 为当前稳定版，三项变化均标注来自已读官方正文，
并说明第三方版本列表未被采用。旧版 2 次搜索/2 次抓取预算下，本次链路刚好能完成；
下面两组才会触发旧的硬拦截。

**第 2、3 组：“大结果”溯源与首次失败/修正**

第 2 组是常规溯源查询。模型用了 **3 次搜索**，在旧策略下第 3 次搜索会被直接拒绝。
它读取了虎嗅《人人想拿大结果》和红网《别被“大结果”绑架了生活》正文，得出
“夜场行话 → 情感博主 → 全网玩梗”的解释，并明确标注新浪财经和百度百科只看到
搜索摘要、未读正文，且“最早出处没有可核验的一手记录”。

第 3 组进一步要求“最早的一手来源”。模型用了 **4 次搜索、3 次抓取**，读取：

- <https://finance.sina.com.cn/wm/2026-08-14/doc-ininfvzv2931408.shtml>
- <https://timeline.sohu.com/news/pLqOYTn8ax>
- <https://zqb.cyol.com/pc/content/202608/24/content_429813.html>

最终结论是“没有找到最早报道或一手采访”：三篇正文均是二手评论/转述，且互相引用
“夜场行话”说法；模型没有编造最早出处，而是说明证据边界和可继续追查的方向。
这组实际触发了旧版 2 次搜索上限和 2 次抓取上限之外的调用。若沿用旧策略，
第 3 次搜索和第 3 次抓取会被拦截，第三篇正文无法读取；本轮自适应预算允许模型
在存在明确证据缺口时继续，而不是被固定数字提前截断。

**第 4 组：错误前提修正**

用户询问“2026 年 11 月教育部本科专业备案和审批结果通知”。模型检索后读取教育部
官方栏目页和两份通知正文，纠正了前提：2026 年没有 11 月的该通知；栏目中 2026 年
只有 4 月 28 日发布的《普通高等学校本科专业目录（2026年）》通知。最近一份“备案
和审批结果”通知是 2025 年 4 月 22 日发布的 2024 年度通知（教高函〔2025〕3号）。
本组用了 **3 次抓取**，旧版 2 次抓取上限会阻止读取第三份正文。

**记录边界**

- 以上是真实 CLI 运行记录，不是 fixture、Fake HTTP 或 Mock 搜索结果。
- 所有引用链接均来自实际工具结果；未读取正文的材料已明确标为“仅搜索摘要”。
- “大结果”是网络热词，本轮只能证明现有公开材料如何描述它，不能证明其绝对最早
  出处；第 3 组如实记录了“没有找到一手来源”。
- 如果后续 Provider 网络失败或 Key 失效，应记录为 `error`/`disabled`，不能用
  离线 Mock 搜索替代，也不能把失败写成成功。

#### 2026-12-02 简洁检索、/trace、/history 与 Gradio 折叠过程验收

基线为 `7514dca`。当前搜索 Provider 固定为 Tavily、DeepSeek Search、Bing RSS；
DuckDuckGo 已作为历史 Provider 删除。CLI 默认显示紧凑编号步骤：

```text
正在搜索并阅读来源…
[1] 搜索 “滑动变祖器 网页版 链接” · 成功
[2] 读取《滑动变祖器 · 梁学实验室》 · 成功
检索完成：阅读 2 篇正文 · 用时 13.1 秒。输入 /trace 查看检索过程。
```

最终回答仍使用独立 Panel；`/trace` 按需显示实际搜索词、来源品牌、读取页面
标题和链接、成功/失败/超时、停止原因和总耗时；`/trace 3` 只显示第 3 步；
`/history` 显示当前进程内
最近 15 组问答（从旧到新）。`/verbose` 输入后显示“未知命令”，已完全移除；
退出只使用 `/exit`。

| # | 实际查询 | Provider | 搜索/抓取 | 有效正文 | 耗时 | 停止原因 |
| --- | --- | --- | ---: | ---: | ---: | --- |
| 1 | 滑动变祖器网页版链接 | Tavily / DeepSeek / Bing 均 success | 2 / 2 | 2 | 13.1s | 模型判断证据足够 |
| 2 | 为何名人都变成饮料，比如科比和冰红茶，孙宇晨是啥饮料 | Tavily / DeepSeek / Bing 均 success | 2 / 3（1 次 403） | 2 | 16.7s | 模型判断证据足够 |
| 3 | APEC 期间，川普赞美的带帽子的美食是啥 | Tavily / DeepSeek / Bing 均 success | 2 / 2 | 2 | 14.4s | 模型判断证据足够 |

**第 1 组：滑动变祖器网页版链接**

本次 `/trace` 实际记录：

```text
[1] 搜索 “滑动变祖器” · 来源：Tavily / DeepSeek / Bing
[2] 搜索 “滑动变祖器 梗 出处” · 来源：Tavily / DeepSeek / Bing
[3] 读取《GitHub - Lichtspektrum/liang-intensity-calibrator…》 · 成功 · 正文 4404 字
    链接：https://github.com/Lichtspektrum/liang-intensity-calibrator
[4] 读取《滑动变祖器_探索_萌导航》 · 成功 · 正文 1071 字
    链接：https://www.moe48.com/explore/b262726d-a913-4958-8936-d76de62c21e9
停止：已获得 2 篇有效正文，模型结束检索并整理回答 · 总耗时 13.1 秒
```

最终回答给出项目 README 中的在线体验地址
<https://lichtspektrum.github.io/liang-intensity-calibrator/> 和源码仓库，并明确
说明“没有实际打开这两个站点验证当前可访问性”。关于梗的出处，回答只列出搜索
摘要中的冲突说法（梁文锋/成龙等），没有把任一未读正文的说法当成定论。

首次组合会话中，一个页面返回 `HTTP 410 Gone`；模型改用其他候选继续读取，最终
仍有 2 篇有效正文。该失败记录保留在 `/tmp/accept2_combined.log` 的本次验收过程
中，没有把它隐藏为成功。

**第 2 组：名人与饮料梗**

实际搜索词为“科比 冰红茶 梗 出处”和“孙宇晨 饮料 梗”。抓取结果：

- 萌娘百科“牢o”页面：`HTTP 403 Forbidden`，未读到正文；
- 新浪科技/快科技《同音品牌遭网友恶搞！景田纯净水…》：
  <https://finance.sina.cn/tech/2026-08-29/detail-inipyfhx9273088.d.html?fromtech=1>；
- 新浪新闻《孙宇晨说喝汽油桶，结果用的水壶不到四十块》：
  <https://www.sina.cn/news/detail/5353314193770510.html>。

最终回答把“科比—冰红茶”的配色/旧照说法明确标为“仅搜索摘要、未核实原文”，
把孙宇晨部分区分为已读正文和自媒体转述，并列出“景田/大水”两个常见说法，
没有指定一个没有证据的固定对应关系。

**第 3 组：APEC“帽子菜”**

实际搜索词包括“APEC 特朗普 称赞 带帽子 美食”“特朗普 APEC 峰会 美食 帽子 梗”
等。读取页面包括：

- <https://www.sina.cn/news/detail/5369160798308236.html>（正文 3441 字）；
- <https://www.hkcna.hk/cn/content/s6b06438be4b0f1a1d8daf0e2.html>（正文 2773 字）。

最终回答的结论是“没有官方确认”，并区分已读正文、媒体推测和网友猜测；最流行的
说法是“鹏城迎宾冷盘”及盖在冷盘上的瓷器“帽子”，但没有把推测写成官方事实。

**`/history` 真实验证**

在同一次 CLI 会话中连续执行“滑动变祖器网页版链接”和“APEC 期间，川普赞美的
带帽子的美食是啥”，`/history` 输出：

```text
最近 2 组问答（从旧到新）：
[1] 用户：滑动变祖器网页版链接
    答：已核实到官方在线入口。
[2] 用户：APEC 期间，川普赞美的带帽子的美食是啥
    答：结论 目前最可信的说法是“鹏城迎宾冷盘”。
```

回答预览会移除 Markdown 标题、强调、表格竖线、链接目标和其他符号干扰，
只保留第一个自然句。普通音乐搜索和下载不会覆盖最近一次 Web `/trace`。

**Gradio 真实验收**

实际启动 `scripts/run_ui.py`（`127.0.0.1:7861`），并用 Gradio 客户端调用
`/handle_web_query` 提交“APEC 期间，川普赞美的带帽子的美食是啥”。服务返回：

- 最终回答 Markdown；
- 摘要“检索完成：阅读 3 篇正文 · 用时 23.2 秒”；
- 折叠面板内容：3 次搜索、4 次抓取尝试（其中香港 01 页面失败）、3 篇有效正文，
  以及可点击的新浪、卫星通讯社等来源链接。

`build_demo()` 组件检查确认 `gr.Accordion("查看检索过程", open=False)` 默认折叠。
当前环境没有浏览器自动化工具，因此“展开折叠面板”只完成了组件/服务层验证，
未做真实浏览器点击；不把服务层提交说成浏览器交互验收。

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

- 231 个测试全部离线，不依赖真实网络；
- 覆盖 Agent 回退、自适应检索预算（超过旧 2 次限制继续、连续无新增停止、硬上限有限回答、并行调用去重）、Tavily/DeepSeek/Bing 融合与 Provider 状态、模糊查询规划、`/trace` 与 `/history` 展示、Gradio 折叠过程、搜索→抓取→回答、收费标签与账号权限、多首下载、网页正文解析与私网防护、网易云适配、清洗、UI、采集和调度；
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
