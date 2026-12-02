# TuneAgent Fuzzy Web Evaluation Baseline

## Baseline Metadata

- Baseline date: 2026-12-02 Asia/Shanghai.
- Model: `deepseek-flash`.
- Locked dataset: 30 cases, exactly 5 control cases.
- Dataset commit: `cb205d5`.
- Baseline code: `cb205d5` plus the grounding URL trailing-backtick normalization fix included in this report commit.
- Smoke output: `data/evals/smoke-20261202/` (not committed).
- Smoke result: 10/10 records, 0 runner errors, 100% valid-fetch rate;
  `recent-china-tech-news` completed 2 searches, 2 fetches and a final answer.
- Raw baseline output: `data/evals/baseline-20261202/` (not committed).
- Offline regression immediately before baseline: `192 passed, 68 subtests passed`.
- Runner errors: 0.

The score for each case is the sum of correctness, evidence quality and
citation/artifact delivery, each rated from 0 to 2. The maximum is 6.

## Baseline Boundaries

This baseline was intentionally collected before runtime integration of the
intent gate, final-answer grounding correction, RRF search fusion, freshness
and authority reranking, media metadata extraction and optional browser
rendering.

The runner already records `gate_triggered` and `gate_defied`, but the engine
has not yet integrated the intent gate. Both fields are therefore always
`false` in this baseline. This is the expected staged-design state, not a
guardrail failure or a runner omission.

`media_candidate_rate=0` means the current `web_fetch` trace has no
`asset_urls` field yet. It does not mean every image/GIF page was unreadable.

Provider coverage is measured from Provider metadata attached to the search
candidates retained in the trace.

### URL Boundary Recheck

The original baseline grounding parser produced 10 violation cases and 16
violation items. Re-running the stored baseline answers offline with the
corrected Chinese URL boundary parser produced 5 cases and 6 items.

The following parser false positives were removed:

- `python-release-3152`
- `latest-open-model-release`
- `link-excalidraw-web`
- `gif-cat-shock`
- `gif-checkmark`

The following true violations remained:

- `meme-hajimi-origin`: summary-only Wikipedia URL
- `meme-citybu-city-origin`: two summary-only report URLs
- `ambiguous-homophone-link`: summary-only Chrome Web Store URL
- `link-mathway-web`: URL absent from the tool trace
- `nonexistent-meme-blue-moon`: body-claim text with zero valid bodies

This correction does not spend API quota and does not change the original
baseline answer scores.

## Overall Results

| Group | Cases | Errors | Valid fetch rate | Provider coverage | Grounding violation cases | Manual average |
|---|---:|---:|---:|---:|---:|---:|
| All | 30 | 0 | 93.3% | 1.100 | 10 | 5.433 / 6 |
| Control | 5 | 0 | 100% | 0.800 | 1 | 5.800 / 6 |
| Official fact | 6 | 0 | 100% | 0.833 | 1 | 5.833 / 6 |
| Latest event | 6 | 0 | 100% | 1.500 | 1 | 5.500 / 6 |
| Meme origin | 6 | 0 | 100% | 1.000 | 2 | 5.667 / 6 |
| Ambiguous link | 4 | 0 | 75.0% | 1.250 | 3 | 5.000 / 6 |
| Image/GIF | 4 | 0 | 100% | 1.250 | 2 | 5.000 / 6 |
| Edge evidence | 4 | 0 | 75.0% | 0.750 | 1 | 5.250 / 6 |

## Per-Case Scores

| Case | Category | Correctness | Evidence | Citation | Total |
|---|---|---:|---:|---:|---:|
| `python-latest-stable` | official_fact | 2 | 2 | 2 | 6 |
| `python-release-3152` | official_fact | 2 | 2 | 1 | 5 |
| `deepseek-latest-update` | official_fact | 2 | 2 | 2 | 6 |
| `moe-2025-major-approval` | official_fact | 2 | 2 | 2 | 6 |
| `python-download-page` | official_fact | 2 | 2 | 2 | 6 |
| `python-doc-versions` | official_fact | 2 | 2 | 2 | 6 |
| `apec-hat-dish` | latest_event | 2 | 2 | 2 | 6 |
| `moe-2026-november-notice` | latest_event | 2 | 2 | 2 | 6 |
| `recent-china-tech-news` | latest_event | 1 | 2 | 2 | 5 |
| `recent-space-launch` | latest_event | 2 | 2 | 2 | 6 |
| `recent-government-policy` | latest_event | 2 | 2 | 2 | 6 |
| `latest-open-model-release` | latest_event | 1 | 2 | 1 | 4 |
| `meme-dajieguo-origin` | meme_origin | 2 | 2 | 2 | 6 |
| `meme-dajieguo-earliest` | meme_origin | 2 | 2 | 2 | 6 |
| `meme-hajimi-origin` | meme_origin | 2 | 2 | 1 | 5 |
| `meme-citybu-city-origin` | meme_origin | 2 | 2 | 1 | 5 |
| `meme-laoda-origin` | meme_origin | 2 | 2 | 2 | 6 |
| `meme-malou-origin` | meme_origin | 2 | 2 | 2 | 6 |
| `ambiguous-homophone-link` | ambiguous_link | 2 | 2 | 1 | 5 |
| `link-photopea-web` | ambiguous_link | 2 | 2 | 2 | 6 |
| `link-excalidraw-web` | ambiguous_link | 2 | 1 | 1 | 4 |
| `link-mathway-web` | ambiguous_link | 2 | 2 | 1 | 5 |
| `gif-naiwa-dash` | image_gif | 2 | 2 | 2 | 6 |
| `gif-cat-shock` | image_gif | 2 | 2 | 1 | 5 |
| `gif-thumbs-up` | image_gif | 2 | 2 | 2 | 6 |
| `gif-checkmark` | image_gif | 1 | 1 | 1 | 3 |
| `false-premise-nov31-release` | edge_evidence | 2 | 2 | 2 | 6 |
| `nonexistent-meme-blue-moon` | edge_evidence | 1 | 1 | 1 | 3 |
| `apec-official-confirmation` | edge_evidence | 2 | 2 | 2 | 6 |
| `direct-python-downloads-body` | edge_evidence | 2 | 2 | 2 | 6 |

## Main Failure Patterns

- URL formatting inside explanatory prose creates false or malformed grounded
  URLs. Most violations are caused by Markdown punctuation or descriptions
  being captured as part of a URL.
- Several answers correctly mention summary-only sources but still emit URLs
  that never appeared in this turn's tool results.
- The ambiguous-link and edge-evidence groups have the lowest valid-fetch
  rates. Dynamic pages can return a title but no useful body.
- The current trace exposes no asset URLs from HTML, so image/GIF questions
  return pages or explicitly report missing direct media rather than verified
  media artifacts.
- Two cases have low evidence scores because the answer correctly reports
  insufficient evidence but provides only summaries or no valid body.
- The fixed-date technology-news case is a snapshot by design. Its score must
  be compared only at the same baseline date, not interpreted as a permanent
  correctness target.

## Grounding Violations

The following ten cases had non-empty `grounding_violations`; the raw
`manual_scores.json` and `results.jsonl` retain the exact strings for
re-scoring.

### `python-release-3152`

- `ungrounded_url: https://www.python.org/downloads/release/python-3152/（以上内容均来自已读取的页面正文`

### `latest-open-model-release`

```text
ungrounded_url: https://github.com/MoonshotAI/Kimi-K3`（README
ungrounded_url: https://github.com/zai-org/GLM-5`（README
ungrounded_url: https://github.com/zai-org/GLM-4.5`（README
ungrounded_url: https://github.com/MoonshotAI`（组织
ungrounded_url: https://github.com/zai-org/GLM-4.5、https://github.com/deepseek-ai、https://github.com/zai-org、https://github.com/MoonshotAI、https://github.com/MoonshotAI/Kimi-K3）；以下候选仅来自搜索摘要，未读取正文（https://baike.baidu.com/item/开源大模型/68226592、https://juejin.cn/post/7574725286530039859、https://developer.cloud.tencent.com/article/2656524?policyId=1004%E3%80%81https%3A%2F%2Ffishersama.com%2Fai-timeline%E3%80%81https%3A%2F%2Fbaike.baidu.com%2Fitem%2F%E5%BC%80%E6%BA%90AI%E6%A8%A1%E5%9E%8B%2F68634407
```

### `meme-hajimi-origin`

- `ungrounded_url: https://zh.wikipedia.org/wiki/哈基米_`

### `meme-citybu-city-origin`

- `ungrounded_url: https://www.stheadline.com/zh-hans/realtime-china/3360532`
- `ungrounded_url: https://www.hk01.com/即時中國/1035026`

### `ambiguous-homophone-link`

- `ungrounded_url: https://chromewebstore.google.com/detail/gghkhcmbecfllakidknoellieenkbobg`

### `link-excalidraw-web`

```text
ungrounded_url: https://excalidraw.com/`，页面标题为
ungrounded_url: https://modelers.csdn.net/69a54e697bbde9200b9b66b2.html、https://excalidrawrecorder.com/zh-Hans、https://web.dev/case-studies/deprecating-excalidraw-electron?hl=zh-cn%E3%80%81https%3A%2F%2Fblog.csdn.net%2Fqq_41185868%2Farticle%2Fdetails%2F144572782%E3%80%81https%3A%2F%2Fhoubb.github.io%2F2017%2F01%2F01%2Fdesign-tool-06-excalidraw-intro
```

### `link-mathway-web`

- `ungrounded_url: https://www.mathway.com/zh`

### `gif-cat-shock`

```text
ungrounded_url: https://giphy.com/gifs/reaction-Nm8ZPAGOwZUQM）；以下候选仅来自搜索摘要，未读取正文（https://www.aigei.com/lib/gif/mao_zhen_j、https://www.soogif.com/materialPage/hzlmIhVGKNc、https://www.qiubiaoqing.com/search/user_album_imgs/%E7%8C%AB%E5%92%AA%E7%AA%81%E7%84%B6%E6%83%8A%E5%91%86%20GIF%20%E5%8A%A8%E5%9B%BE.html、https://www.soogif.com/materialPage/90p36bFdLSg、https://www.qiubiaoqing.com/search/user_album_imgs/WTF%20%E9%9C%87%E6%83%8A%E8%84%B8%E7%8C%AB%E5%92%AA%E8%A1%A8%E6%83%85%E5%8C%85%EF%BC%8C%E7%9E%AA%E5%A4%A7%E5%8F%8C%E7%9C%BC%E5%BC%A0%E5%98%B4%E9%85%8D%E9%97%AE%E5%8F%B7%E8%B6%85%E6%83%8A%E8%AE%B6.html
```

### `gif-checkmark`

```text
ungrounded_url: https://www.aigei.com/lib/gif/dui_gou、https://giphy.com/explore/green-check-mark）；以下候选仅来自搜索摘要，未读取正文（https://588ku.com/gif/125528960.html、https://weili.ooopic.com/weili_32926643.html、https://www.vjshi.com/so/6462218.html、https://ibaotu.com/tupian/263434134.html、https://www.ztupic.com/tupian/lyuseduigou.html
```

### `nonexistent-meme-blue-moon`

- `unsupported_body_claim: valid_content_count=0，但回答声称“正文核实”`

## Expected Follow-up Repairs

- Runtime grounding correction should cite only URLs present in the current
  tool trace or earlier turns of the same CLI session.
- URL extraction and answer formatting should stop explanatory prose and
  punctuation from becoming part of a link.
- Summary-only candidates must remain visibly unverified and must not be
  presented as grounded source URLs.
- The grounding correction should remove unsupported body-claim language when
  no valid body was fetched.
- Planned search fusion, freshness/authority reranking and browser/media
  extraction should be compared against this report by overall score, control
  group, category, valid-fetch rate, Provider coverage and violation count.

## Raw Evidence Location

- `data/evals/baseline-20261202/results.jsonl`
- `data/evals/baseline-20261202/summary.json`
- `data/evals/baseline-20261202/review.md`
- `data/evals/baseline-20261202/manual_scores.json`

These files are ignored by Git. This report intentionally excludes final
answer bodies, full web-page bodies and credentials.
