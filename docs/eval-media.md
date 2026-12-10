# Media and Dynamic Page Regression

## Scope

This stage adds:

- OpenGraph, Twitter Card, JSON-LD and HTML media extraction;
- conditional HEAD verification for media queries;
- direct image/GIF fetching;
- SPA-shell detection;
- optional Playwright rendering;
- media-aware trace and grounding semantics.

The Web UI was removed in the subsequent cleanup stage; search ranking was not
changed in this media stage.

## Implementation Summary

- `web_fetch` now returns metadata, all page media candidates, verified asset
  URLs and renderer information.
- Automatic HEAD verification runs only when the user query has the
  `web_intent` artifact category. At most three candidates are checked in
  parallel with a four-second timeout each.
- `asset_urls` contains every real page candidate, including HEAD failures.
  `verified_asset_urls` contains only successful media checks. Grounding accepts
  both because both came from the tool result.
- Direct GIF/image requests are verified from the response itself and do not
  count as read article bodies.
- SPA detection requires an app/root container, very little visible text and
  high script density. A short complete text page is not classified as a shell.
- Playwright is optional via `.[browser]`; missing Playwright, launch failure or
  timeout safely falls back to static rendering.
- Full tests use an injected fake Playwright page. They do not require Chromium.
- Final offline regression: `226 passed, 75 subtests passed`.

## Eight-Case Regression

Baseline and current results use the same four ambiguous-link/dynamic-page
cases and four image/GIF cases.

| Metric | Baseline | Current |
|---|---:|---:|
| Manual average | 5.0 / 6 | 6.0 / 6 |
| Image/GIF manual average | 5.0 / 6 | 6.0 / 6 |
| Ambiguous-link manual average | 5.0 / 6 | 6.0 / 6 |
| Media candidate rate | 0% | 100% |
| GIF/image cases with candidates | 0 / 4 | 4 / 4 |
| GIF/image cases with verified media | 0 / 4 | 4 / 4 |
| Ambiguous-link valid-fetch rate | 75% | 75% |
| Grounding violation cases | 3 after parser recheck | 0 |
| Runner errors | 0 | 0 |
| BadRequest cases | 0 | 0 |

All four image/GIF questions returned at least one verified direct media URL.
The green-checkmark case improved from an answer that could not supply a
verified GIF to two verified Cliply GIF URLs.

Dynamic pages still depend on metadata when full browser rendering is not
installed. The Excalidraw case improved through title, description and
OpenGraph extraction while honestly noting that interactive canvas behavior was
not verified.

## Raw Output

- `data/evals/media-20261202-r2/results.jsonl`
- `data/evals/media-20261202-r2/summary.json`
- `data/evals/media-20261202-r2/review.md`
- `data/evals/media-20261202-r2/manual_scores.json`

These files are ignored by Git and do not contain credentials or full web-page
bodies.
