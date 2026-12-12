"""Aggregation orchestrator: sources -> per-hour :class:`SignalVector` rows.

The pipeline is deliberately small at its edges and generous in the middle:

1. Resolve the ticker to a symbol/name/term set.
2. Ask every available provider for its ticker-relevant (and, optionally,
   trending) headlines, concurrently through a thread pool.
3. Collapse cross-source duplicates, remembering which sources carried each
   story.
4. Keep only articles inside the lookback window for aggregation, bucket by
   UTC hour.
5. Score each bucket's headlines and aggregate into a
   :class:`~ticker_news_signals.models.SignalVector`.
6. Return the vectors alongside a :class:`DataQuality` block that records
   every error, throttle, skip and missing field.

All network access goes through providers, so tests can substitute fakes.
"""

from __future__ import annotations

import contextlib
import html
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .cache import Cache, CacheLimits, MemoryCache, NullCache, SQLiteCache
from .capabilities import Capability
from .client import NewsClient
from .config import Config
from .http import HttpClient, RateLimiter
from .logging_config import log_event
from .models import (
    DataQuality,
    MissingField,
    NewsArticle,
    Provenance,
    RateLimitInfo,
    SignalResult,
    SignalVector,
    SkippedSource,
    SocialPost,
    SourceErrorRecord,
)
from .providers import GNewsProvider, NewsProvider, ProviderContext, registry, select
from .reconcile import DedupeResult, dedupe, sentiment_dispersion
from .resolve import ResolvedTicker, resolve_ticker
from .sentiment import score_batch_detail
from .social import aggregate_social, dedupe_posts
from .utils import (
    base_symbol,
    ensure_utc,
    floor_to_hour,
    isoformat_utc,
    normalize_ticker,
    now_utc,
    period_for_hours,
)

#: Default age within which a headline marks its hour as novel. Kept as a module
#: constant for back-compat; :attr:`Config.novelty_minutes` is the live value.
NOVELTY_WINDOW = timedelta(minutes=15)


# --------------------------------------------------------------------------- helpers


def _feed_period(config: Config, lookback_hours: int) -> str:
    """The provider query period that covers *lookback_hours*.

    A period pinned on the config (``TNS_PERIOD`` / ``TICKER_NEWS_PERIOD`` or
    ``Config(period=...)``) always wins; otherwise the query window is sized
    from the lookback so a multi-day aggregation is actually covered by the
    feed query instead of silently stopping at the provider default.
    """
    return config.period or period_for_hours(lookback_hours)


def build_cache(config: Config) -> Cache:
    """Select the cache implementation the config asks for."""
    if config.cache_path is not None:
        return SQLiteCache(
            config.cache_path,
            limits=CacheLimits(
                max_entries=config.cache_max_entries,
                max_bytes=config.cache_max_bytes,
            ),
        )
    if config.cache_enabled:
        return MemoryCache()
    return NullCache()


# --------------------------------------------------------------------------- back-compat helpers


def _dedupe(articles: Iterable[NewsArticle]) -> list[NewsArticle]:
    """Drop duplicates by URL (falling back to normalised title); returns the list.

    Kept as a module-level helper for back-compat with existing callers/tests;
    :func:`ticker_news_signals.reconcile.dedupe` is the richer entry point.
    """
    return dedupe(articles).articles


def collect_articles(
    ticker: str,
    *,
    client: NewsClient | None = None,
    max_results: int = 100,
) -> list[NewsArticle]:
    """Gather and deduplicate candidate headlines for *ticker* (single source).

    A convenience wrapper around the GNews client used by older callers;
    :func:`fetch_result` runs the full multi-source orchestrator.
    """
    client = client or NewsClient()
    base = base_symbol(ticker)
    raw: list[NewsArticle] = []
    raw.extend(client.search(base, max_results=max_results))
    raw.extend(client.search_by_topic("DIGITAL CURRENCIES", max_results=max_results))
    articles = _dedupe(raw)
    log_event(
        "ticker_news_signals.pipeline",
        "collected candidate articles",
        level="INFO",
        ticker=normalize_ticker(ticker),
        fetched=len(raw),
        unique=len(articles),
    )
    return articles


def _headline(article: NewsArticle) -> str:
    """The scored text for an article: title, HTML-entities unescaped."""
    return html.unescape(article.title).strip()


def _is_novel(items: list[NewsArticle], now: datetime, window: timedelta) -> bool:
    """True when *items* contain an article newer than the novelty window."""
    for article in items:
        published = article.published_dt or now
        if now - published <= window:
            return True
    return False


def _dedupe_errors(items: list[SourceErrorRecord]) -> tuple[SourceErrorRecord, ...]:
    seen: set[tuple[str, str, str]] = set()
    out: list[SourceErrorRecord] = []
    for item in items:
        key = (item.source, item.capability, item.message)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def _dedupe_throttled(items: list[RateLimitInfo]) -> tuple[RateLimitInfo, ...]:
    seen: set[tuple[str, str]] = set()
    out: list[RateLimitInfo] = []
    for item in items:
        key = (item.source, item.capability)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def _dedupe_missing(items: list[MissingField]) -> tuple[MissingField, ...]:
    seen: set[tuple[str, str]] = set()
    out: list[MissingField] = []
    for item in items:
        key = (item.field, item.reason)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


# --------------------------------------------------------------------------- orchestrator


def _chosen_providers(
    config: Config,
    *,
    providers: tuple[type[NewsProvider], ...] | None,
    client: NewsClient | None,
    sources: tuple[str, ...] | None = None,
) -> tuple[type[NewsProvider], ...]:
    """Pick the provider set for a run.

    An explicit ``client`` pins the run to GNews (the documented single-source
    back-compat path). An explicit ``providers`` tuple is honoured as-is.
    Otherwise the ``sources`` selection applies (``None`` => the news
    ``config.sources``, empty => all).

    Social runs pass ``config.social_sources`` here so the news ``TNS_SOURCES``
    filter never hides a social provider (and vice versa).
    """
    wanted = config.sources if sources is None else sources
    if client is not None:
        chosen: tuple[type[NewsProvider], ...] = (GNewsProvider,)
    elif providers is not None:
        chosen = tuple(providers)
    else:
        chosen = select(wanted)
    # The selection still filters an explicitly-passed provider tuple, so a
    # caller can keep a tall registry but only exercise a subset in a given run.
    if wanted:
        filtered = tuple(cls for cls in chosen if cls.name in wanted)
        chosen = filtered or chosen
    return chosen


@dataclass(slots=True)
class _PreparedProviders:
    """Everything one capability-scoped provider pass prepared."""

    contexts: dict[str, ProviderContext]
    instances: dict[str, NewsProvider]
    skipped: list[SkippedSource]
    setup_errors: list[SourceErrorRecord]
    plan: list[tuple[str, Capability]]


def _prepare_providers(
    config: Config,
    *,
    providers: tuple[type[NewsProvider], ...] | None,
    client: NewsClient | None,
    caps: frozenset[Capability],
    cache: Cache,
    http: HttpClient,
    sources: tuple[str, ...] | None = None,
) -> _PreparedProviders:
    """Instantiate the providers that can answer *caps*.

    Availability, rate-limit and constructor failures are recorded and skipped
    exactly as in the pre-refactor orchestrator; one broken source never sinks
    the run. The returned plan contains only capabilities in *caps*, so a
    news pass can never call ``fetch_social`` (and vice versa).
    """
    chosen = _chosen_providers(config, providers=providers, client=client, sources=sources)
    prepared = _PreparedProviders(contexts={}, instances={}, skipped=[], setup_errors=[], plan=[])
    for cls in chosen:
        if not (cls.supports & caps):
            # A provider that cannot answer this channel is not even
            # instantiated: a news run never touches a social adapter.
            continue
        try:
            ok, reason = cls.available(config)
        except Exception as exc:  # a broken provider must not sink the run
            prepared.setup_errors.append(_setup_error(cls.name, "available", exc))
            prepared.skipped.append(
                SkippedSource(source=cls.name, reason=f"availability check failed: {exc}")
            )
            continue
        if not ok:
            prepared.skipped.append(SkippedSource(source=cls.name, reason=reason or "unavailable"))
            continue
        try:
            rpm = cls.rate_limit_rpm(config)
            context = ProviderContext(
                config=config,
                http=http.view(cls.name),
                cache=cache,
                limiter=RateLimiter(rpm, name=cls.name),
            )
            instance = _instantiate(cls, context, client)
        except Exception as exc:
            # An unusable rpm or a throwing ``__init__`` is recorded and the
            # provider is skipped; the remaining sources still run.
            prepared.setup_errors.append(_setup_error(cls.name, "setup", exc))
            prepared.skipped.append(
                SkippedSource(source=cls.name, reason=f"initialisation failed: {exc}")
            )
            continue
        prepared.contexts[cls.name] = context
        prepared.instances[cls.name] = instance
        prepared.plan.extend((cls.name, cap) for cap in _ordered_caps(cls.supports) if cap in caps)
    return prepared


def _run_plan(
    prepared: _PreparedProviders,
    asset: ResolvedTicker,
    max_results: int,
) -> list[Any]:
    """Run every planned capability concurrently, preserving plan order.

    A provider exception is recorded on its own context and never aborts the
    other sources. The flat list preserves the pre-refactor ordering: provider
    order, then capability order (``NEWS`` before ``TRENDING`` before
    ``SOCIAL``), which keeps first-seen dedupe semantics stable.
    """
    out: list[Any] = []
    if not prepared.plan:
        return out
    with ThreadPoolExecutor(max_workers=max(1, len(prepared.plan))) as pool:
        futures = {
            pool.submit(_run_capability, prepared.instances[name], cap, asset, max_results): (
                name,
                cap,
            )
            for name, cap in prepared.plan
        }
        for future, (name, cap) in futures.items():
            try:
                out.extend(future.result())
            except Exception as exc:  # recorded, never fatal
                prepared.contexts[name].note_error(name, cap, exc)
    return out


def _close_prepared(prepared: _PreparedProviders | None) -> None:
    if prepared is None:
        return
    for provider in prepared.instances.values():
        # Teardown must never mask an assembled result.
        with contextlib.suppress(Exception):
            provider.close()


def fetch_result(
    ticker: str,
    lookback_hours: int = 1,
    *,
    client: NewsClient | None = None,
    now: datetime | None = None,
    config: Config | None = None,
    providers: tuple[type[NewsProvider], ...] | None = None,
    max_results: int | None = None,
    include_social: bool | None = None,
) -> SignalResult:
    """Run the full pipeline and return vectors plus a quality block.

    Parameters
    ----------
    ticker:
        Any market spelling (``ETH/USD``, ``eth-usd``, ``ETH``).
    lookback_hours:
        Hours of history (from *now*) to aggregate.
    client:
        A :class:`NewsClient`, pinning the run to the GNews source (back-compat).
        A pinned client also disables the social channel.
    now:
        Fixed "current" time for tests; defaults to UTC now.
    config:
        Base configuration; defaults to :meth:`Config.from_env`. The provider
        query period is sized from *lookback_hours* unless ``config.period`` is
        pinned (e.g. via ``TNS_PERIOD``).
    providers:
        Explicit provider classes; overrides the config's source selection.
    max_results:
        Per-source result ceiling; overrides ``config.max_results``.
    include_social:
        ``None`` follows :attr:`Config.social_enabled` (default off); ``True``
        forces the social channel for this call; ``False`` disables it.
        Social posts are collected into :attr:`SignalResult.social_posts`; the
        weighted social vectors are produced by the social aggregation slice.
    """
    base_config = config or Config.from_env()
    config = base_config.with_overrides(
        lookback_hours=lookback_hours,
        max_results=max_results,
        period=_feed_period(base_config, lookback_hours),
    )
    asset = resolve_ticker(ticker)
    current = ensure_utc(now_utc() if now is None else now)
    cutoff = current - timedelta(hours=lookback_hours)
    novelty = timedelta(minutes=config.novelty_minutes)

    want_social = config.social_enabled if include_social is None else include_social
    if client is not None:
        want_social = False

    cache = build_cache(config)
    http = HttpClient(config=config)
    news_prepared: _PreparedProviders | None = None
    social_prepared: _PreparedProviders | None = None
    raw_articles: list[NewsArticle] = []
    raw_posts: list[SocialPost] = []
    try:
        news_prepared = _prepare_providers(
            config,
            providers=providers,
            client=client,
            caps=frozenset({Capability.NEWS, Capability.TRENDING}),
            cache=cache,
            http=http,
        )
        raw_articles = _run_plan(news_prepared, asset, config.max_results)
        if want_social:
            social_prepared = _prepare_providers(
                config,
                providers=providers,
                client=client,
                caps=frozenset({Capability.SOCIAL}),
                cache=cache,
                http=http,
                sources=config.social_sources,
            )
            raw_posts = _run_plan(social_prepared, asset, config.social_max_results)
    finally:
        _close_prepared(news_prepared)
        _close_prepared(social_prepared)
        http.close()
        if isinstance(cache, SQLiteCache):
            cache.close()

    assert news_prepared is not None  # raised above otherwise

    result = dedupe(raw_articles)
    vectors = _aggregate(
        asset=asset,
        dedupe_result=result,
        current=current,
        cutoff=cutoff,
        novelty=novelty,
        config=config,
    )

    quality = _build_quality(
        contexts=news_prepared.contexts,
        items=result.articles,
        sources_by_key=result.sources_by_key,
        duplicates_removed=result.duplicates_removed,
        skipped=news_prepared.skipped,
        setup_errors=news_prepared.setup_errors,
        articles_fetched=len(raw_articles),
        current=current,
        label="news",
    )

    social_dedupe = dedupe_posts(raw_posts)
    social_vectors: list[SignalVector] = []
    if social_prepared is not None:
        social_quality = _build_quality(
            contexts=social_prepared.contexts,
            items=social_dedupe.posts,
            sources_by_key=social_dedupe.sources_by_key,
            duplicates_removed=social_dedupe.duplicates_removed,
            skipped=social_prepared.skipped,
            setup_errors=social_prepared.setup_errors,
            articles_fetched=len(raw_posts),
            current=current,
            label="social",
        )
        quality = _merge_quality(quality, social_quality)
        social_vectors = aggregate_social(
            social_dedupe.posts,
            asset=asset,
            current=current,
            cutoff=cutoff,
            config=config,
        )

    log_event(
        "ticker_news_signals.pipeline",
        "built signal vectors",
        level="INFO",
        ticker=asset.symbol,
        lookback_hours=lookback_hours,
        buckets=len(vectors),
        sources=len(quality.sources_used),
        errors=len(quality.errors),
        social_posts=len(social_dedupe.posts),
    )

    return SignalResult(
        ticker=asset.symbol,
        vectors=vectors,
        data_quality=quality,
        generated_at=current,
        query=ticker,
        resolved_symbol=asset.base,
        resolved_name=asset.name,
        articles=tuple(result.articles),
        social_vectors=social_vectors,
        social_posts=tuple(social_dedupe.posts),
    )


def fetch_signals(
    ticker: str,
    lookback_hours: int = 1,
    *,
    client: NewsClient | None = None,
    now: datetime | None = None,
    config: Config | None = None,
    providers: tuple[type[NewsProvider], ...] | None = None,
) -> list[SignalVector]:
    """Compute one :class:`SignalVector` per non-empty UTC hour in the window.

    A trailing *lookback_hours* window touches up to ``lookback_hours + 1``
    clock-hour buckets (e.g. 3h at 21:20 covers 18:20–21:20, i.e. the 18:00,
    19:00, 20:00 and 21:00 buckets), each counting only the in-window
    headlines.

    A thin wrapper over :func:`fetch_result` preserving the original signature
    and return type. Use :func:`fetch_result` when the quality block or the
    underlying articles are needed.
    """
    return fetch_result(
        ticker,
        lookback_hours=lookback_hours,
        client=client,
        now=now,
        config=config,
        providers=providers,
    ).vectors


def articles_in_window(
    articles: Iterable[NewsArticle],
    *,
    hours: int = 1,
    end: datetime | None = None,
) -> tuple[NewsArticle, ...]:
    """Headlines whose publish time falls inside the trailing *hours* window.

    *end* is the right edge of the window (defaults to UTC now). An article
    with an unparseable publish time is treated as published at *end* — the
    same rule the aggregator uses — so an undated feed entry is never silently
    dropped. Future-dated entries are clamped to *end*. The result is sorted
    newest first.
    """
    if hours < 0:
        raise ValueError(f"hours must be >= 0, got {hours}")
    current = ensure_utc(end) if end is not None else now_utc()
    cutoff = current - timedelta(hours=hours)

    kept: list[tuple[datetime, NewsArticle]] = []
    for item in articles:
        published = item.published_dt or current
        if published > current:
            published = current
        if published >= cutoff:
            kept.append((published, item))
    kept.sort(key=lambda pair: pair[0], reverse=True)
    return tuple(item for _published, item in kept)


def fetch_news(
    ticker: str,
    lookback_hours: int = 1,
    *,
    client: NewsClient | None = None,
    now: datetime | None = None,
    config: Config | None = None,
    providers: tuple[type[NewsProvider], ...] | None = None,
    max_results: int | None = None,
) -> tuple[NewsArticle, ...]:
    """The deduplicated, ticker-relevant headlines inside the trailing window.

    Convenience over :func:`fetch_result` for callers that want the news
    itself rather than the per-hour sentiment vectors. Articles are filtered
    to the window and to the resolved ticker's terms (title/summary whole-word
    match — the same rule the RSS provider applies, so trend-only headlines
    about other assets are dropped), then sorted newest first. This differs
    from :attr:`~ticker_news_signals.models.SignalResult.articles`, which holds
    every headline the fetch returned. Use :func:`fetch_result` when the
    vectors or the ``data_quality`` block matter too.
    """
    asset = resolve_ticker(ticker)
    result = fetch_result(
        ticker,
        lookback_hours=lookback_hours,
        client=client,
        now=now,
        config=config,
        providers=providers,
        max_results=max_results,
    )
    windowed = articles_in_window(result.articles, hours=lookback_hours, end=result.generated_at)
    return tuple(
        article for article in windowed if asset.matches(f"{article.title} {article.description}")
    )


# --------------------------------------------------------------------------- internals


def _instantiate(
    cls: type[NewsProvider], context: ProviderContext, client: NewsClient | None
) -> NewsProvider:
    """Build a provider instance, threading the back-compat client into GNews."""
    if client is not None and issubclass(cls, GNewsProvider):
        return cls(context, client=client)
    return cls(context)


def _setup_error(source: str, capability: str, exc: BaseException) -> SourceErrorRecord:
    """A tolerated provider-setup failure (availability check or ``__init__``)."""
    return SourceErrorRecord(
        source=source,
        capability=capability,
        exception_type=type(exc).__name__,
        message=str(exc) or repr(exc),
    )


def _ordered_caps(supported: frozenset[Capability]) -> list[Capability]:
    order = (Capability.NEWS, Capability.TRENDING, Capability.SOCIAL)
    return [cap for cap in order if cap in supported]


def _run_capability(
    provider: NewsProvider, capability: Capability, asset: ResolvedTicker, max_results: int
) -> tuple[NewsArticle, ...] | tuple[SocialPost, ...]:
    if capability is Capability.NEWS:
        return provider.fetch_news(asset, max_results=max_results)
    if capability is Capability.TRENDING:
        return provider.fetch_trending(max_results=max_results)
    if capability is Capability.SOCIAL:
        return provider.fetch_social(asset, max_results=max_results)
    return ()


def _aggregate(
    *,
    asset: ResolvedTicker,
    dedupe_result: DedupeResult,
    current: datetime,
    cutoff: datetime,
    novelty: timedelta,
    config: Config,
) -> list[SignalVector]:
    buckets: dict[datetime, list[NewsArticle]] = defaultdict(list)
    for article in dedupe_result.articles:
        published = article.published_dt or current
        if published > current:
            # Future-dated feed entry (clock skew, scheduled posts): treat as now
            # so it buckets into the current hour rather than a phantom future one.
            published = current
        if published < cutoff:
            continue
        buckets[floor_to_hour(published)].append(article)

    vectors: list[SignalVector] = []
    for hour in sorted(buckets):
        items = buckets[hour]
        detailed = score_batch_detail(
            (_headline(article) for article in items), backend=config.sentiment_backend
        )
        samples = [sample for sample, _components in detailed]
        components = [components for _sample, components in detailed]
        count = len(items)
        sources = sorted(
            {source for article in items for source in dedupe_result.sources_for(article)}
        )
        # Per-headline scorer disagreement: how far the ensemble's constituents
        # diverged on this headline, averaged over the hour (0.0 for a single
        # backend, whose per-headline components are length-1).
        scorer_std = (
            round(
                sum(sentiment_dispersion(list(component)) for component in components)
                / max(1, count),
                4,
            )
            if count
            else 0.0
        )
        # Most polarising headlines (largest |score|) tell the reader what drove
        # the bucket's mean, rather than the first three in feed order.
        ranked = sorted(
            zip(items, samples, strict=True), key=lambda pair: abs(pair[1]), reverse=True
        )
        top = [_headline(article) for article, _score in ranked[:3]]
        vectors.append(
            SignalVector(
                ticker=asset.symbol,
                timestamp=isoformat_utc(hour),
                sentiment_score=round(sum(samples) / count, 4) if count else 0.0,
                article_count=count,
                novelty_flag=_is_novel(items, current, novelty),
                source_count=len(sources),
                sentiment_std=round(sentiment_dispersion(samples), 4),
                scorer_std=scorer_std,
                sources=tuple(sources),
                top_headlines=tuple(top),
            )
        )
    return vectors


def _build_quality(
    *,
    contexts: dict[str, ProviderContext],
    items: list[Any],
    sources_by_key: dict[str, tuple[str, ...]],
    duplicates_removed: int,
    skipped: list[SkippedSource],
    setup_errors: list[SourceErrorRecord],
    articles_fetched: int,
    current: datetime,
    label: str = "news",
) -> DataQuality:
    """Assemble one channel's quality block.

    Channel-neutral: the caller passes the deduped items and the source map, so
    the same accountability rules apply to headlines and social posts.
    """
    provenance: dict[str, Provenance] = {}
    errors: list[SourceErrorRecord] = list(setup_errors)
    throttled: list[RateLimitInfo] = []
    missing: list[MissingField] = []
    for context in contexts.values():
        provenance.update(context.provenance)
        errors.extend(context.errors)
        throttled.extend(context.rate_limited)
        missing.extend(context.missing)

    sources_used = tuple(
        sorted({source for sources in sources_by_key.values() for source in sources})
    )

    if not items:
        missing.append(
            MissingField(
                field=label,
                reason=(
                    f"no provider returned ticker-relevant {label} in the window "
                    "(see data_quality.errors / skipped)"
                ),
            )
        )

    return DataQuality(
        provenance=provenance,
        errors=_dedupe_errors(errors),
        rate_limited=_dedupe_throttled(throttled),
        skipped=tuple(skipped),
        missing=_dedupe_missing(missing),
        sources_used=sources_used,
        duplicates_removed=duplicates_removed,
        articles_fetched=articles_fetched,
    )


def _merge_quality(news: DataQuality, social: DataQuality) -> DataQuality:
    """Merge the news and social quality blocks without losing accountability."""
    return DataQuality(
        provenance={**news.provenance, **social.provenance},
        errors=_dedupe_errors([*news.errors, *social.errors]),
        rate_limited=_dedupe_throttled([*news.rate_limited, *social.rate_limited]),
        skipped=(*news.skipped, *social.skipped),
        missing=_dedupe_missing([*news.missing, *social.missing]),
        sources_used=tuple(sorted({*news.sources_used, *social.sources_used})),
        duplicates_removed=news.duplicates_removed + social.duplicates_removed,
        articles_fetched=news.articles_fetched + social.articles_fetched,
    )


__all__ = [
    "NOVELTY_WINDOW",
    "articles_in_window",
    "build_cache",
    "collect_articles",
    "fetch_news",
    "fetch_result",
    "fetch_signals",
    "registry",
]
