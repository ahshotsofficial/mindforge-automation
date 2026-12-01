# Research output (`content/research/`)

This directory holds the **Phase 2 Viral Research Engine** output. It is
separate from `content/state.json`, `content/content_map.json` and
`content/uploads.json` and never overwrites them.

| File | Written by | Purpose |
|---|---|---|
| `latest.json` | `research.py` | Full, atomic snapshot of the most recent run |
| `manual_candidates.json` | you (optional) | Offline candidates with optional real view counts |
| `README.md` | repository | This document |

The run history lives next to the content folder in
`content/research_history.json`.

## Free research (no API key)

1. **YouTube channel RSS** — `https://www.youtube.com/feeds/videos.xml?channel_id=...`
   is public, needs no key, and exposes recent titles, video IDs, publish
   dates and view counts. It does **not** expose duration, so Shorts status is
   unknown in free mode and is labelled as such.
2. **Manual candidates** — put real public videos in
   `manual_candidates.json`. Views are optional; missing views stay `null`.
3. **Offline bank fallback** — when no public data is available, the engine
   ranks **unused** Mindforge bank topics by niche fit and repetition only.
   Every row is marked low confidence and no statistics are invented.

## Optional API key

Set `YOUTUBE_DATA_API_KEY` (public, read-only YouTube Data API v3 key) to add:

- exact `duration_seconds` and a length-based Shorts estimate,
- keyword discovery through `search.list` (100 quota units per query, off by
  default),
- more uploads per channel when configured.

The project runs fine without the key. No paid service, OAuth scope, uploader
or credential is used by this engine.

## Configure competitors

Edit `content/research_config.json`:

```json
"competitors": [
  {"name": "Example Psychology Channel", "channel_id": "UCxxxxxxxxxxxxxxxxxxxxxx"}
]
```

Channel IDs start with `UC` and are 24 characters. For API calls the uploads
playlist is derived as `UU...`, which avoids an extra `channels.list` request.

## Run

```bash
python research.py                  # online: RSS (+ API when the key is set)
python research.py --offline        # no network
python research.py --json           # print the full report
python research.py --no-persist     # dry run, nothing written
python research.py --outdir demo    # write latest.json + history to demo/
```

## What the report contains

- `schema_version`, `generated_at`, `mode`, `data_quality`
- `sources` — RSS / API / manual status, errors and quota notes
- `channels` — sample size, median views, confidence, duration note
- `videos` — title, URL, publish date, views, duration (`null` when unknown)
- `outliers` — only videos with enough data and `ratio >= outlier_multiple`
- `hooks` — reusable opening patterns with samples and measured ratios
- `topics` — ranked suggestions with per-component scores and reasons
- `rejected_topics` - filtered-out topics with an explicit rejection reason
- `recommendations` — in-bank, non-blocked topics safe for generation
- `warnings` and `notes` — every limitation and estimate is explicit

## Outlier score

```
ratio = views / channel_median_views
score = 100 * log(ratio) / log(6)      # clamped 0..100
```

A score is only emitted when the channel has at least
`limits.min_samples_for_outlier` videos with view counts (default 3). Missing
views produce `null`, never a guessed number. A title alone is never treated as
proof of virality.

## Ranking components

| Component | Meaning |
|---|---|
| `audience_interest` | Log-scaled relative median views (a proxy, not a promise) |
| `recency` | Exponential decay from the newest sampled upload |
| `outlier` | Best transparent outlier score in the cluster |
| `niche_relevance` | Configurable psychology keyword score, with hard exclusions and soft penalties |
| `repetition_freedom` | `100 - repetition_penalty` from `content_map.json` |

`final` is a weighted average over available components. Missing components are
skipped instead of being treated as zero, and every reason is written into the
row.

## Niche filtering

`niche_rules` in `content/research_config.json` makes the filter editable without
touching code:

| Key | Purpose |
|---|---|
| `priority_keywords` | Strong psychology / habits / relationships signals |
| `positive_keywords` | Supporting self-improvement and mental-health signals |
| `exclude_keywords` | Hard exclusions for clearly unrelated gaming/celebrity formats |
| `negative_keywords` | Soft penalties for entertainment words (movie, sports, music) |
| `min_relevance` | Acceptance threshold (default `25.0`/100) |
| `negative_penalty` | Points removed per soft entertainment signal (default `15`) |
| `priority_weight` / `positive_weight` | Points added per matched keyword |
| `bank_bonus` / `explicit_bank_bonus` | Bonuses for genuine / manual bank matches |

Hard exclusions reject the topic outright. Soft penalties still allow a genuine
psychology angle such as "the psychology of movies". A bank match must share a
specific subject token with the bank topic; a lone generic token like `effect`,
`bias` or `rule` is never enough. Every row exposes `accepted`,
`rejection_reason`, `niche_signals` and plain-English `reasons`, and rejected
clusters are kept in `rejected_topics` for audit.

## Phase 1 integration gate

`generate.py` reads this directory only through `content/research/latest.json`.
A recommendation may influence topic selection only when **all** are true:

1. `schema_version == 1`,
2. `generated_at` is within 3 days,
3. the file is valid JSON with at least one topic,
4. the row has `in_bank: true`, a matching `bank_topic` and is not marked
   `accepted: false`,
5. the topic is not blocked by `content_map.json` / `state.json`.

Otherwise Phase 1 selection runs exactly as before. `MF_RESEARCH=0` (or
`false` / `off` / `no`) disables the integration entirely. Network, API or
corrupt-data failures never stop generation.

## Safety

- No upload, OAuth, workflow, secret, privacy or ledger code lives here.
- No paid API, scraping or new dependency.
- Writes are atomic (`*.tmp` + `os.replace`); corrupt JSON is backed up as
  `*.corrupt` before replacement.
- `state.json`, `content_map.json`, `uploads.json` and `hook_bank.json` are
  read-only to this engine.
