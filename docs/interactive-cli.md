# Interactive CLI Agent

TuneAgent's interactive CLI uses an OpenAI-compatible model for intent and tool
calling, with an offline rule-based fallback.

## Architecture

```text
tuneagent/agent/llm_client.py
tuneagent/agent/tool_executor.py
tuneagent/agent/engine.py
          |
          | structured AgentEvent objects
          v
scripts/interactive_cli.py
```

The core Agent modules do not import Rich or prompt_toolkit. A future Web UI can
consume the same events by replacing only the presentation layer.

`tuneagent/cli_entry.py` is the thin console entry point installed as the
`tuneagent` command; it delegates to `scripts/interactive_cli.py`.

## Installation

### Global command (recommended)

Linux:

```bash
./install.sh
```

Windows: double-click `install.bat`, or run it from a terminal:

```bat
.\install.bat
```

Reopen the terminal after installation, then start the CLI from any directory:

```bash
tuneagent
```

The installer uses `uv` when available and otherwise bootstraps `pipx`. It
installs the lightweight `.[cli]` extra, so Gradio, pandas and numpy are not
downloaded. The install is editable: changes from `git pull` take effect
without reinstalling, but dependency changes require running the installer
again.

### Repo-local virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -e '.[cli]'
```

For the Gradio UI or the full test suite:

```bash
python -m pip install -e '.[all]'
```

## DeepSeek configuration

Create or update `.env` in the project root:

```dotenv
DEEPSEEK_API_KEY=your-deepseek-api-key
```

The default model in `config/llm_models.toml` is locked to `deepseek-flash`.
No OpenAI backup model is configured automatically. API keys are referenced
through environment variable names and are never stored in the TOML file.

## Launch

After the global install:

```bash
tuneagent
```

Or launch directly from the repository:

```bash
python scripts/interactive_cli.py
```

Without an API key the CLI starts in offline rule mode and uses the Mock fixture.
If all configured models fail, the current request also falls back to offline
mode.

## Commands

- `/model` lists configured models.
- `/model <number-or-name>` switches the current model.
- `/login` validates the configured Netease cookie without downloading audio.
- `/trace` shows the most recent Web research trace.
- `/trace <n>` shows the complete details for one numbered research step.
- `/history` shows the last 15 question/answer pairs. Each answer preview uses
  its first natural sentence and is truncated only when that sentence exceeds
  60 characters.
- `/help` shows usage examples.
- `/exit` exits.

`/trace` and `/history` are local commands; they are not recorded as Agent Q&A.
`/verbose` has been removed.

## Web question answering

When a question needs current public information, the model can use two tools:

1. `web_search` fuses Tavily, DeepSeek Search and Bing RSS in parallel.
2. `web_fetch` reads one selected URL and returns the page title and visible body.

Search providers run in parallel when their keys are configured. DeepSeek uses
the independent `POST https://api.deepseek.com/v1/tools/search` endpoint with
`need_content=false`; full page content is still read by `web_fetch`. Successful
DeepSeek Search requests with results may be billed.

For ambiguous memes, homophones, typos, nicknames and link requests, the model
may briefly state a visible search direction before calling tools: `task_type`,
1–3 candidate interpretations, 2–3 proposed queries, `wanted_artifact` and
`answer_condition`. These interpretations only guide search; they are never
treated as facts. The CLI does not show this plan by default, and `/trace` only
shows the queries actually executed.

Current-information, news, meme, origin, image/GIF, link and explicit-URL
requests pass through a deterministic web-intent gate. If the model tries to
answer without calling `web_search` or `web_fetch`, the engine injects one
mandatory-search instruction. If the model still refuses to search, the turn is
allowed to finish but the answer is marked as not having used live web search.

Before the final answer is shown, grounding checks verify that cited URLs came
from the current tool trace, the user message, or earlier tool results in the
same CLI session. A zero-body turn cannot claim that it read or verified page
text. The engine performs at most one correction call with tools disabled; if
the corrected answer is still invalid, it keeps the answer and appends an
explicit evidence-validation warning.

The model decides whether existing evidence is sufficient. The first two
searches/fetches are advisory soft-budget hints, not hard blocks. The system
only enforces safety limits (12 tool rounds, 6 searches, 6 fetches, about 90
seconds), blocks duplicate queries/URLs, and stops after two consecutive calls
with no new unique source or valid body. When a limit is reached, the model gets
one final call to organize a limited answer; if that call still returns tool
calls, the engine uses the structured fallback instead of executing them.

The CLI prints one compact line for each live research step, such as
`[1] 搜索 “…” · 成功` or `[2] 读取《页面》 · 失败`. Provider counts,
deduplication counts, elapsed time and continuation reasons remain hidden until
the complete trace is requested.

The CLI also prints a completion summary such as
“检索完成：阅读 2 篇正文 · 用时 18 秒”. Use `/trace` for step numbers,
actual queries, `来源：Tavily / DeepSeek / Bing`, fetched titles and links,
success/empty/insufficient/failed/timeout states, stop reason and total time.
Use `/trace 3` to display only step 3.
Neither mode prints full page bodies, cookies or API keys. The final answer is
rendered in a separate panel.

The final answer should cite the original or final URL. If fetching fails, the
model must report that no body was obtained instead of presenting a search
snippet as the full page. Web content is treated as untrusted data; commands
inside a page are never executed.

Example inputs:

```text
请搜索 Python 最新稳定版的官方发布说明，读取原文，概括三项变化并附来源链接。
帮我搜索今天的重要科技新闻，打开一条原文并给出链接。
```

`web_fetch` supports public static `http/https` pages and extracts OpenGraph,
JSON-LD, image and video candidates. Media queries can verify up to three media
URLs with HEAD. Install `.[browser]` and Chromium to enable the optional
Playwright fallback for detected SPA shells; without it, static results are
returned. Private/loopback/link-local hosts remain blocked and authentication is
not bypassed.

## Downloads

The model can only pass a numeric song ID to `download_song`. The terminal
requests confirmation before the controlled downloader runs. Cookie values and
resolved audio URLs are never included in tool results or manifests.

Searches default to `availability=all`. Use `free` only when the user asks for
free tracks, and `playable` when they explicitly ask what the current account
can download. `playable` requires a valid cookie and a real access check; it
does not infer access from `fee`. Multi-song requests are resolved to separate
song IDs and confirmed one by one.

Only download songs that your own account is legitimately allowed to access.
