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
| `exclude_keywords` | Hard exclusions for clearly unrelated gaming/celebrity-name formats |
| `contextual_exclude_keywords` | Words such as `gossip`, `celebrity` and `prank` that are allowed only with explicit psychology framing or a specific concept |
| `negative_keywords` | Soft penalties for entertainment words (movie, sports, music) |
| `broad_keywords` | Useful but non-specific words (`brain`, `memory`, `social`, `motivation`); never sufficient alone |
| `min_relevance` | Acceptance threshold (default `25.0`/100) |
| `negative_penalty` | Points removed per soft entertainment signal (default `15`) |
| `priority_weight` / `positive_weight` | Points added per matched keyword |
| `bank_bonus` / `explicit_bank_bonus` | Bonuses for genuine / manual bank matches |

### Acceptance rule

A topic is accepted only when it carries **at least one genuinely specific**
psychology concept or behaviour signal. Broad words are supporting context, not
evidence: they never count as specific whether they appear in
`priority_keywords` or `positive_keywords`. Two broad words alone (for example
`Memory and Focus`, `Stress and Sleep` or `Brain and Memory`) are always
rejected. Supporting context can strengthen a specific concept. A genuine BANK
match can supply a specific bank concept (for example `Spotlight Effect`) or
strengthen one; an explicit manual `bank_topic` can only strengthen, never
replace, genuine psychology evidence.

A lone broad word such as `brain`, `mental`, `dating`, `health`, `memory`,
`social`, `motivation` or `relationship` is never sufficient. `broad_keywords`
makes that list editable. Every row still exposes `accepted`,
`rejection_reason`, `niche_signals` (including `broad`, `specific`,
`contextual_excluded`, `secondary_excluded`, `secondary_contextual` and
`manual_excluded`) and plain-English `reasons`.

Hard exclusions reject a candidate outright when the excluded signal appears in
its own title or extracted topic — including manual candidates. A genuine BANK
match never overrides that check. `gossip`, `celebrity` and `prank` are
contextual exclusions: clearly unrelated recaps are still rejected, while a
narrowly framed subject such as `The Psychology of Gossip` or `Why We Gossip`
can pass. Celebrity names remain unconditional hard exclusions.

For ordinary researched clusters, an excluded word that appears only in another
source title is tolerated when the representative title and the cluster carry
enough genuine evidence; the exclusion is reported under
`secondary_excluded` / `secondary_contextual`. Manually supplied candidate
titles are checked individually, even when a different title becomes the
representative, so a manual title cannot hide an exclusion behind the cluster.

Topic labels preserve the original title wording, normalise unicode
apostrophes and punctuation, drop bracketed asides and trailing upload
boilerplate, and no longer truncate to the first four tokens (so `Don't` never
becomes `Don t`). BANK matching evaluates the extracted label, the
representative title and every source title in the cluster, using normalised
plurals and possessives. Broad and generic tokens are filtered out of the
overlap, so `Self`, `Social`, `Growth`, `Motivation`, `Attention`, `Memory` or
`Sleep` cannot create a match on their own; exact bank phrases and strong
multi-token concepts still score `1.0` / `>= 0.9`.

### Legacy `niche_keywords`

`niche_keywords` (the pre-`niche_rules` list) is still supported: it continues
to drive the offline bank fallback. When a config defines no `niche_rules`
block, those words are also promoted to priority signals so older configs keep
influencing live relevance. Configs that define `niche_rules` are unchanged.

## Phase 1 integration gate

`generate.py` reads this directory only through `content/research/latest.json`.
A recommendation may influence topic selection only when **all** are true:

1. `schema_version == 1`,
2. `generated_at` is within 3 days,
3. the file is valid JSON with at least one topic,
4. the row has `in_bank: true`, a matching `bank_topic` and `accepted: true`,
5. the topic is not blocked by `content_map.json` / `state.json`.

Otherwise Phase 1 selection runs exactly as before. `MF_RESEARCH=0` (or
`false` / `off` / `no`) disables the integration entirely. Network, API or
corrupt-data failures never stop generation.

`accepted` fails closed: only the literal boolean `true` is usable. Boolean
`false`, numeric `0`, an empty string, string spellings (`"false"`, `"0"`,
`"off"`, `"no"`) and a missing `accepted` field are all treated as not
accepted. `limits.max_recommendations` bounds `topics`,
`recommendations` and the diagnostic `rejected_topics` list while preserving
rank order and de-duplication. Recommendations are selected from the **full**
ranked topic list before either list is capped, so a non-bank topic in the
capped `topics` slice cannot hide an eligible bank recommendation. `generate.py`
prefers the separately capped `recommendations` list when it is present and
falls back to `topics` for older or hand-written reports.
`stats.topics_total` and `stats.topics_rejected_total` record the pre-limit
counts.

## Safety

- No upload, OAuth, workflow, secret, privacy or ledger code lives here.
- No paid API, scraping or new dependency.
- Writes are atomic (`*.tmp` + `os.replace`); corrupt JSON is backed up as
  `*.corrupt` before replacement.
- `state.json`, `content_map.json`, `uploads.json` and `hook_bank.json` are
  read-only to this engine.
