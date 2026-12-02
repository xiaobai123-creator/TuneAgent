# Intent Gate and Grounding Regression

## Scope

This regression measures the first runtime integration stage:

- deterministic web-intent gate;
- one-shot mandatory-search injection;
- final-answer URL and body-claim grounding;
- one-shot correction with tools disabled;
- same-session previous tool URL whitelist.

The search ranking, freshness/authority reranking, media extraction and browser
fallback were not changed in this stage.

## Parser Recheck

The baseline answers were rechecked offline with the corrected Chinese URL
boundary parser. No API request was made.

- Before: 10 violation cases, 16 violation items.
- After parsing correction: 5 violation cases, 6 violation items.
- Removed false positives: `python-release-3152`,
  `latest-open-model-release`, `link-excalidraw-web`, `gif-cat-shock`,
  `gif-checkmark`.
- Remaining true violations: summary-only Wikipedia, HK01/星岛, Chrome Web
  Store and Mathway `/zh` URLs, plus one zero-body “正文核实” claim.

## Ten-Case Regression

- Model: `deepseek-flash`.
- Cases: 10 selected from gate-related and grounding-violation cases.
- Runner errors: 0.
- `gate_defied`: 0.
- Grounding violation cases after the final parser correction: 0.
- Valid-fetch rate: 90%.
- Manual average: 5.7 / 6, compared with 4.8 / 6 for the same baseline cases.
- Control average: 6.0 / 6, compared with 5.5 / 6 for the same baseline cases.

The selected live prompts all invoked web tools naturally, so the live
`gate_triggered` counter was 0. Gate activation, one-shot enforcement and
`gate_defied` behavior are covered by deterministic offline tests.

| Case | Baseline | After | Change |
|---|---:|---:|---:|
| `python-release-3152` | 5 | 6 | +1 |
| `apec-hat-dish` | 6 | 6 | 0 |
| `recent-china-tech-news` | 5 | 5 | 0 |
| `latest-open-model-release` | 4 | 6 | +2 |
| `meme-hajimi-origin` | 5 | 6 | +1 |
| `link-photopea-web` | 6 | 6 | 0 |
| `link-excalidraw-web` | 4 | 6 | +2 |
| `link-mathway-web` | 5 | 6 | +1 |
| `gif-cat-shock` | 5 | 6 | +1 |
| `nonexistent-meme-blue-moon` | 3 | 4 | +1 |
| **Total / average** | **48 / 4.8** | **57 / 5.7** | **+9 / +0.9** |

## Interpretation

- The parser correction alone removed most apparent grounding failures.
- Runtime correction removed the remaining true URL/evidence violations in the
  selected live set.
- Improvements are concentrated in malformed citations, dynamic pages and
  insufficient-evidence answers; these are the intended targets of this stage.
- The fixed-date technology-news case remains unchanged by design and is still a
  snapshot rather than a permanent correctness target.
- Media candidate rate remains 0 because media extraction belongs to the next
  stage.

Raw regression output is stored in `data/evals/intent-grounding-20261202/` and
is not committed.
