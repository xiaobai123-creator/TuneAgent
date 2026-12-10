# RRF Search Fusion Evaluation

## Fixed Ten-Case Set

The same case IDs were used before and after RRF:

1. `python-latest-stable`
2. `moe-2025-major-approval`
3. `python-download-page`
4. `deepseek-latest-update`
5. `apec-hat-dish`
6. `recent-china-tech-news`
7. `recent-government-policy`
8. `latest-open-model-release`
9. `meme-dajieguo-origin`
10. `ambiguous-homophone-link`

## RRF Independent Comparison

This comparison isolates the search-fusion stage. Both runs used the final
intent gate, grounding and media capabilities.

| Metric | Before RRF | After RRF |
|---|---:|---:|
| Cases | 10 | 10 |
| Runner errors | 0 | 0 |
| Manual average | 6.0 / 6 | 6.0 / 6 |
| Valid-fetch rate | 100% | 100% |
| Grounding violation cases | 0 | 0 |
| Provider coverage | 1.300 | 2.700 |
| Control average | 6.0 / 6 | 6.0 / 6 |

RRF did not lower the fixed-set answer score and materially increased the
number of Providers represented in retained results. A first post-RRF run had
two answer-format regressions where the model omitted links or fetched less
evidence; a deterministic source appendix was added for answers with no URL,
and the final same-set run above was repeated without changing the case IDs.

## Cumulative Comparison

This comparison includes every completed stage: intent gate, grounding, media
extraction, Playwright fallback, and RRF.

| Metric | Locked baseline | Current |
|---|---:|---:|
| Cases | 30 | 30 |
| Runner errors | 0 | 0 |
| Manual average | 5.433 / 6 | 5.800 / 6 |
| Control average | 5.800 / 6 | 6.000 / 6 |
| Valid-fetch rate | 93.3% | 86.7% |
| Provider coverage | 1.100 | 2.600 |
| Media candidate rate | 0% | 100% |
| Grounding violation cases | 10 stored / 5 after parser recheck | 2 |

The cumulative manual improvement is +0.367 points, or +6.75%.

Group results:

- Official facts: 6.000 / 6.
- Latest events: 6.000 / 6.
- Meme origin: 5.167 / 6.
- Ambiguous links: 6.000 / 6.
- Image/GIF: 6.000 / 6.
- Edge evidence: 5.750 / 6.

Two meme cases retain grounding warnings:

- `meme-hajimi-origin`: one Wikipedia URL not present in the tool result.
- `meme-malou-origin`: zero valid body while the answer says “原文核实”.

These warnings are reported rather than hidden. They are not part of the
fixed-ten RRF comparison.

## Valid-Fetch Rate Attribution

The cumulative valid-fetch rate decreased from 93.3% to 86.7%. Exactly two
cases changed from `valid_content_count > 0` to zero:

| Case | Baseline valid bodies | Current valid bodies | Current attempted pages | Classification |
|---|---:|---:|---|---|
| `meme-hajimi-origin` | 2: Gamersky and Huxiu | 0 | Wikipedia and Moegirl Encyclopedia | community/encyclopedia; access denied or HTTP 403 |
| `meme-malou-origin` | 1: The Paper | 0 | Baidu Baike and Toutiao | community/encyclopedia; HTTP 403 or empty body |

These are not metadata-backed successes. Both answers fall back mainly to search
snippets and retain the grounding warnings described above. No official page,
government page, product documentation page or ordinary static news article
changed from a valid body to zero in the cumulative run.

Because the regression is confined to anti-bot-protected community and
encyclopedia pages, `search_ranking.toml` was not adjusted to overfit these two
queries.

Known limitation: the two community meme fetch failures are caused by target-site
anti-scraping behavior (HTTP 403) and are unrelated to ranking; for similar
questions in the final evaluation, the expected behavior is to state the
evidence boundary honestly.

## Determinism and Diagnostics

- The same mocked Provider input now produces identical result order,
  `provider_ranks`, `fusion_score` and source sets across repeated runs.
- Full Tavily results no longer prevent a successful DeepSeek Provider from
  appearing in the final result set.
- Freshness, authority, domain soft limits and `site:` exemptions are covered
  by deterministic tests.
- Playwright failures now write `renderer_error` to metadata and fetch trace
  diagnostics instead of silently disappearing.
- Final offline suite: `231 passed, 75 subtests passed`.

## Raw Output

- `data/evals/rrf-reference-20261210/`
- `data/evals/rrf-after-20261210-r2/`
- `data/evals/rrf-full-after-20261210/`

Raw files are ignored by Git.
