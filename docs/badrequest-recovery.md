# BadRequest Diagnosis and History Recovery

## Reported Failure

After a multi-tool web-research turn, later DeepSeek requests repeatedly failed
with `BadRequestError`. The CLI only displayed the exception class name, so the
actual API rejection reason was unavailable.

## Confirmed Defects

- `LLMClient.complete()` replaced the original exception text with only the
  exception class name.
- `_trim_history()` kept the last 39 raw messages and could start in the middle
  of an assistant tool-call block.
- A 400 response immediately entered offline fallback without attempting to
  rebuild malformed history.

## Implemented Fixes

- Bad-request and failover error messages now preserve the sanitized SDK error
  text, HTTP status and exception type. API keys, Bearer tokens and
  `Authorization` values are redacted.
- History trimming now works on legal message groups:
  - orphan tool results are removed;
  - assistant tool-call blocks with missing results are removed together with
    their partial tool results;
  - tool IDs must match the parent assistant exactly;
  - trimming never starts with a tool message or splits a complete tool block.
- HTTP 400 / `BadRequestError` triggers one conservative history rebuild using
  `system + recent legal groups`, then retries the same model request once.
- If the retry still fails, the rebuilt legal history is retained and the
  existing offline fallback runs with the original sanitized error detail.

## Automated Verification

- Bad-request details are visible to the CLI fallback layer.
- API keys and Bearer/Authorization values are redacted.
- History beyond 40 messages remains structurally valid when the theoretical
  cut lands inside a multi-tool block.
- Orphan tool results and incomplete assistant tool-call parents are both
  discarded.
- 400 -> rebuild -> success performs exactly two requests.
- 400 -> rebuild -> failure performs exactly two requests and then falls back.
- Full offline suite: `207 passed, 68 subtests passed`.

## Real CLI Verification

A real PTY CLI session used one long-running `AgentEngine` and executed four
consecutive web-research questions:

1. Python latest stable release;
2. origin of the “大结果” meme;
3. the APEC “hat dish” question;
4. celebrity-drink memes.

Each turn performed searches and multiple fetches. All four completed without a
400 response, and the final `/history` output showed all four question/answer
pairs. No retry response body was produced because no BadRequest occurred.

An earlier non-TTY piped run encountered transient `APIConnectionError`; a
standalone Agent call and the subsequent PTY session succeeded. This was a
network/CLI-transport issue, not an HTTP 400.

The failed piped attempt is stored at `/tmp/tuneagent_badrequest_cli_retry.log`;
the successful interaction was observed directly in the PTY session. Neither
contains API credentials.
