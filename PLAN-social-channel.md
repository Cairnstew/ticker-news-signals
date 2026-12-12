# Plan: add a social-media signal channel

Status: implemented (v0.3): model/config, capability-scoped pipeline, Bluesky
and Mastodon providers, weighted aggregation, CLI/export/render, docs and
tests. Reddit and StockTwits are deferred (blocked from this host); X is out
of scope. This is a plan, not an implementation contract; update it as slices
land.

Live source check (2026-11-29): Bluesky's public AppView
(`api.bsky.app/xrpc/app.bsky.feed.searchPosts`) and Mastodon tag timelines
(`/api/v1/timelines/tag/<tag>`) answer keyless. Reddit's JSON endpoints return
403 HTML and StockTwits returns a Cloudflare challenge from this host, so both
are deferred; the provider scope is Bluesky + Mastodon.

## Goal

Add a second, independently serialized per-hour signal stream sourced from
keyless social platforms, without changing the existing five-field news
contract or the current news vectors.

```
signals[]          # unchanged: NEWS + TRENDING, channel="news"
social_signals[]   # new: SOCIAL, channel="social"
```

Consumers join both on `(ticker, timestamp)`, or ignore social entirely.

## Non-goals (v1)

- Replacing or rescoring the news stream.
- Splitting `TRENDING` out of the news vector. It is deliberate today
  (`providers/rss.py`, `pipeline.py::_aggregate`) and has a dedicated test.
  Treat it as a follow-up.
- X/Twitter. Paid API, no keyless path. Register later as opt-in behind
  `TNS_X_BEARER_TOKEN`, skipped with a reason when absent — the same shape as
  CryptoPanic.
- Historical social data. Wayback has no social archive; `HISTORY` stays
  news-only.
- ML sentiment as the default social scorer. `cryptobert` stays behind `[ml]`.

## Decisions

| Decision | Default | Why |
|---|---|---|
| Social sources in v1 | **Bluesky + Mastodon** (verified keyless from this host); Reddit/StockTwits deferred | Reddit's JSON and StockTwits' API return Cloudflare 403/challenge from here; Bluesky (`api.bsky.app`) and Mastodon tag timelines work without keys |
| Envelope shape | `social_signals[]` array; `signals[]` untouched | Additive; no consumer breakage |
| `channel` field | `to_record()` only, not `to_dict()` | Preserve the canonical five-field contract |
| Default enabled | off; `TNS_SOCIAL=1` / `--social` | Social adds HTTP calls and noisy data |
| Social scorer | `ensemble` default; `cryptobert` opt-in | Crypto social text is slang-heavy |
| `sentiment_score` (social) | unweighted mean | Comparable with news |
| Weighted score | `engagement_weighted_score` | Engagement-weighted, social-specific |
| Result type | `SignalResult.social_vectors` | One result object, two channels |
| Storage | `social_posts[]` in the envelope | Round-trips and replays offline |

## Target output

```json
{
  "schema": "ticker-news-signals/3",
  "results": [{
    "ticker": "BTC_USD",
    "generated_at": "2026-11-29T10:00:00Z",
    "signals": [
      { "ticker": "BTC_USD", "timestamp": "2026-11-29T09:00:00Z",
        "sentiment_score": -0.09, "article_count": 23, "novelty_flag": false,
        "channel": "news", "source_count": 6, "sources": ["gnews", "rss:..."],
        "sentiment_std": 0.29, "scorer_std": 0.0, "top_headlines": ["..."] }
    ],
    "social_signals": [
      { "ticker": "BTC_USD", "timestamp": "2026-11-29T09:00:00Z",
        "sentiment_score": -0.11, "article_count": 412, "novelty_flag": true,
        "channel": "social", "source_count": 3,
        "sources": ["reddit", "stocktwits", "bluesky"],
        "sentiment_std": 0.41, "scorer_std": 0.22,
        "unique_authors": 301, "engagement": 18422,
        "engagement_weighted_score": -0.18,
        "top_posts": ["..."] }
    ],
    "social_posts": [
      { "platform": "reddit", "author": "u/...", "text": "...",
        "url": "https://reddit.com/r/...", "posted_at": "2026-11-29T09:41:02Z",
        "likes": 240, "reposts": 0, "replies": 61, "followers": 0,
        "lang": "en", "label": null }
    ],
    "data_quality": { "provenance": { "...": "..." }, "skipped": [], "...": "..." }
  }]
}
```

`article_count` remains the canonical field; for `channel="social"` it means
posts in the bucket.

## Slices

### Slice 1 — model, capability, config (shared files, one writer)

Files: `models.py`, `capabilities.py`, `providers/base.py`, `config.py`.

- `Capability.SOCIAL` and membership in `OPTIONAL_CAPABILITIES`.
- `SocialPost` dataclass: `platform`, `author`, `text`, `url`, `posted_at`,
  `likes`, `reposts`, `replies`, `followers`, `lang`, `label`;
  `posted_dt`, `engagement`, `dedupe_key`, `to_dict`/`from_dict`.
- `SignalVector`: `channel`, `unique_authors`, `engagement`,
  `engagement_weighted_score`, `top_posts`; `to_dict()` unchanged;
  `to_record()` adds `channel` always and social fields when social.
- `SignalResult`: `social_vectors`, `social_posts`; envelope adds
  `social_signals` and `social_posts`; round-trips.
- `NewsProvider.fetch_social()` no-op hook.
- Config: `social_enabled`, `social_sources`, `social_max_results`,
  `social_cache_ttl`, `social_novelty_minutes`, `social_sentiment_backend`,
  `reddit_subreddits`, `x_bearer_token`; env names as documented.

Acceptance: existing tests pass; old `SignalVector.from_dict` records still
load; news `to_dict()` byte-identical; `SignalResult` round-trips social fields.

### Slice 2 — provider orchestration refactor (no behavior change)

Files: `pipeline.py`.

- Extract `_prepare_providers`, `_run_plan`, `_merge_quality`.
- Gate plans by requested capabilities so SOCIAL providers are never called on
  a news run.
- `fetch_result(..., include_social=False)` keeps today's output unchanged and
  populates social vectors/posts when enabled.

Acceptance: no output change for existing `fetch_result` calls; all pipeline
tests green.

### Slice 3 — Reddit provider

Files: `providers/reddit.py`, `providers/__init__.py`.

- Public JSON search + optional subreddit search.
- Map score → likes, comments → replies; local `asset.matches` filter.
- 30 rpm, `social_cache_ttl`, recorded 403/429, never fatal.

### Slice 4 — StockTwits provider

Files: `providers/stocktwits.py`.

- `<BASE>.X` symbol stream; preserve `entities.sentiment.basic` as `label`.
- 30 rpm, cache, recorded throttles.

### Slice 5 — Bluesky provider

Files: `providers/bluesky.py`.

- Public AppView `searchPosts`; map like/repost/reply counts.
- Convert AT-URI to `bsky.app` URL; 30 rpm, cache, recorded throttles.

### Slice 6 — social aggregation (`social.py`)

New file: `ticker_news_signals/social.py`.

- `collapse_posts` (platform-scoped URL/text dedupe; no cross-platform merge).
- `cap_per_author` (top-N by engagement per platform/author/hour).
- `weight(post) = 1 + log1p(engagement)`.
- `bucket_posts` with the news window semantics (undated=now, future clamped).
- `aggregate_social`: unweighted `sentiment_score`, weighted
  `engagement_weighted_score`, `sentiment_std`, `scorer_std`, platform
  coverage, `unique_authors`, `engagement`, `top_posts`, `novelty_flag`.

### Slice 7 — envelope, CLI, export, render

Files: `cli.py`, `export.py`, `render.py`.

- `pull --social`, `--social-sources`.
- Canonical NDJSON stays news-only; `--extended` adds `channel`.
- `export` gains a `social` resource; `SCHEMA_VERSION` → `ticker-news-signals/3`.
- `flat_metrics` gains social keys and `news_social_divergence`.

### Slice 8 — docs and env example

Files: `README.md`, `INTEGRATION.md`, `.env.example`, `pyproject.toml`.

- Keyless trio, X opt-in, weighting rules, canonical-schema note.
- Version bump to `0.3.0`.

### Slice 9 — QA pass

- `FakeSocialProvider`, broken/unavailable fakes.
- `tests/test_social.py`; model, provider, pipeline, CLI, render, export cases.
- Live smoke test under the `live` marker.

## Validation

```bash
nix develop --command pytest -q -m "not live"
nix develop --command ruff check .
nix develop --command ruff format --check .
nix develop --command pyright
nix flake check --no-build

.venv/bin/python cli.py sources
.venv/bin/python cli.py pull --ticker BTC/USD --lookback-hours 24 --social --json \
  | jq '.results[0] | {news: (.signals|length), social: (.social_signals|length)}'
```

Definition of done: existing tests pass; news `to_dict()` byte-identical; every
new external call mocked in CI; a dead social platform annotates quality and
never empties the hour.

## Rollout

1. Merge behind `TNS_SOCIAL=0`.
2. Dogfood `--social`; inspect `data_quality` for 403/429 rates and coverage.
3. Tune max results, author cap, cache TTL from real volume.
4. Flip default on for the keyless trio only if quality is clean.
5. Add X later behind `TNS_X_BEARER_TOKEN`.

## Risks

| Risk | Mitigation |
|---|---|
| Reddit unauthenticated throttling | low rpm, TTL cache, recorded 429, optional OAuth later |
| StockTwits API/ToS change | small provider; `available()` gates; record skip |
| Bluesky public AppView limits | conservative rpm, cache, skip with reason |
| Social spam/pump raids | author cap, engagement weighting, `unique_authors`, cross-platform coverage |
| Sentiment skew | separate channel and scorer; never overwrite news |
| Schema break | canonical five fields untouched; additive arrays; schema bump |
| Latency | three concurrent calls, 120 s cache; opt-in |
| Scope creep into X/scraping | explicitly out of v1 |

## Follow-ups

- Split `TRENDING` into its own channel.
- First-class `divergence` when both channels cover the same hour.
- Optional Reddit OAuth.
- `cryptobert` default for social once `[ml]` is standard.
- Historical social reconstruction (no keyless archive today).

## Effort

~26 h: model/config 3, pipeline refactor 3, Reddit 3, StockTwits 2, Bluesky 2,
aggregation 4, CLI/export/render 3, docs 2, QA 4. X support is a separate
~1 day.

## First PR

Slice 1 + Slice 2 + tests. No user-visible change; establishes the channel
seam every provider and the aggregator build on.
