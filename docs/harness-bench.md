# Harness Bench Agent Adapter

## Command

The benchmark adapter is a one-prompt, headless executable:

```bash
tuneagent-harness \
  --baseurl "https://bench.example/model/v1" \
  --key "temporary-key" \
  prompt "回答这个问题，并把结果写入 answer.txt。"
```

It can also run directly from the repository:

```bash
./scripts/harness_agent.py \
  --baseurl "https://bench.example/model/v1" \
  --key "temporary-key" \
  prompt "回答这个问题。"
```

The command does not read from stdin, open a terminal UI or request interactive
confirmation. It handles exactly one prompt and exits.

## Model Configuration

- The platform-provided `--baseurl` is used as the OpenAI-compatible API base.
- The platform-provided `--key` is used only for this process.
- The adapter first calls `/models` to obtain the platform-selected model ID.
- `HARNESS_BENCH_MODEL` can explicitly override model discovery.
- Existing `.env` search-provider keys remain available for Tavily/Bing/DeepSeek
  Search, but do not override the temporary answer-model credential.
- Keys are removed from the process environment after the task and redacted
  from error output.

## Result Protocol

The adapter writes exactly one result block to stdout:

```text
<hb_result>
{"answer":"...","outputs":[...],"trace":"/absolute/path/trace.jsonl"}
</hb_result>
```

Diagnostics outside the marker are written to stderr.

## File Tools

The model receives three benchmark-specific tools:

- `read_file(path, max_chars)`
- `write_file(path, content, description?)`
- `list_files(path?, recursive?)`

Paths are confined to the task working directory. Files created by `write_file`
are included in `outputs`. The benchmark adapter does not submit pre-existing
input attachments unless the Agent writes a new output file.

## Trace

Trace is written to:

```text
<task-workspace>/.harness-bench/trace.jsonl
```

It contains system, user, assistant and tool records with:

- continuous `seq` starting at zero;
- `turn=0` for the system prompt and `turn=1` for task messages;
- Unix millisecond timestamps;
- tool name, parsed arguments and parsed result;
- Markdown attachment links replaced by numbered placeholders.

## Limits

- Answer: 1 MiB.
- Trace: 4 MiB.
- Individual generated file: 2 MiB.
- Generated outputs: up to 100 files and 12 MiB total.

## Local Smoke Test

Using a local OpenAI-compatible test endpoint:

```bash
./scripts/harness_agent.py \
  --baseurl "http://127.0.0.1:8000/v1" \
  --key "test-key" \
  prompt "计算 19 与 23 的和，并把结果写入 answer.txt。"
```

Check that:

1. stdout contains exactly one `<hb_result>` block;
2. `outputs` points to readable generated files;
3. the reported trace path exists and each line is valid JSON;
4. the temporary key does not appear in stdout, trace or generated files.
