"""Social-channel helpers.

The social channel is deliberately separate from the news aggregator. This
module owns the pieces that are specific to it: platform-scoped deduplication
(now) and the engagement-weighted per-hour aggregation (added with the social
providers). Keeping it out of :mod:`ticker_news_signals.pipeline` keeps the
news orchestrator about news.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import Config
from .models import SignalVector, SocialPost
from .reconcile import sentiment_dispersion
from .resolve import ResolvedTicker
from .sentiment import score_batch_detail
from .utils import floor_to_hour, isoformat_utc


@dataclass(slots=True)
class SocialDedupe:
    """The outcome of collapsing duplicate social posts within one fetch."""

    posts: list[SocialPost] = field(default_factory=list)
    #: dedupe key -> every platform that carried that post (first-seen order).
    sources_by_key: dict[str, tuple[str, ...]] = field(default_factory=dict)
    duplicates_removed: int = 0


def dedupe_posts(posts: Iterable[SocialPost]) -> SocialDedupe:
    """Collapse posts by :attr:`SocialPost.dedupe_key`.

    The key is platform-scoped, so the same text on Reddit and Bluesky stays
    two posts: cross-platform coverage is itself a signal. The first occurrence
    wins; later copies increment ``duplicates_removed`` but still credit every
    platform that carried the story.
    """
    result = SocialDedupe()
    sources: dict[str, list[str]] = defaultdict(list)
    seen_urls: set[str] = set()
    seen_texts: set[str] = set()
    for post in posts:
        url_key = post.dedupe_key if post.url.strip() else ""
        normalized = " ".join(post.text.lower().split())
        text_key = f"{post.platform}:text:{normalized}" if normalized else ""
        key = url_key or text_key
        if not key:
            continue
        duplicate_by_url = bool(url_key and url_key in seen_urls)
        duplicate_by_text = bool(text_key and text_key in seen_texts)
        if not (duplicate_by_url or duplicate_by_text):
            result.posts.append(post)
            sources[key].append(post.platform)
        else:
            result.duplicates_removed += 1
            # Credit the story that survived, not the discarded duplicate's key.
            canonical = url_key if duplicate_by_url else text_key
            if post.platform and post.platform not in sources[canonical]:
                sources[canonical].append(post.platform)
        if url_key:
            seen_urls.add(url_key)
        if text_key:
            seen_texts.add(text_key)
    result.sources_by_key = {key: tuple(vals) for key, vals in sources.items()}
    return result


def post_weight(post: SocialPost) -> float:
    """Engagement weight for one post.

    A plain mean treats a viral post and an ignored one equally. The log keeps
    one 100k-engagement post from erasing a hundred real ones, while still
    letting volume and reach move the bucket. Every post keeps a floor weight
    of 1.0 so low-engagement chatter still contributes.
    """
    return 1.0 + math.log1p(max(0, post.engagement))


def cap_per_author(posts: Iterable[SocialPost], *, limit: int) -> list[SocialPost]:
    """Keep at most *limit* posts per ``(platform, author)``, highest engagement first.

    One account (or one raid) must not own an hour. The cap is applied after
    bucketing, so a prolific author can still contribute across different
    hours.
    """
    if limit <= 0:
        return list(posts)
    grouped: dict[tuple[str, str], list[SocialPost]] = defaultdict(list)
    for post in posts:
        grouped[(post.platform, post.author)].append(post)
    kept: list[SocialPost] = []
    for group in grouped.values():
        group.sort(key=lambda post: post.engagement, reverse=True)
        kept.extend(group[:limit])
    return kept


def _novel(posts: Iterable[SocialPost], *, current: datetime, window: timedelta) -> bool:
    for post in posts:
        posted = post.posted_dt or current
        if current - posted <= window:
            return True
    return False


def aggregate_social(
    posts: Iterable[SocialPost],
    *,
    asset: ResolvedTicker,
    current: datetime,
    cutoff: datetime,
    config: Config,
) -> list[SignalVector]:
    """Build one engagement-aware :class:`SignalVector` per non-empty UTC hour.

    ``sentiment_score`` is the plain mean (comparable with the news channel);
    ``engagement_weighted_score`` is the social-specific signal. Empty hours
    produce no vector, matching the news aggregator.
    """
    buckets: dict[datetime, list[SocialPost]] = defaultdict(list)
    for post in posts:
        posted = post.posted_dt or current
        if posted > current:
            posted = current
        if posted < cutoff:
            continue
        buckets[floor_to_hour(posted)].append(post)

    novelty_window = timedelta(minutes=config.social_novelty_minutes)
    vectors: list[SignalVector] = []
    for hour in sorted(buckets):
        items = cap_per_author(buckets[hour], limit=config.social_max_posts_per_author)
        if not items:
            continue
        detailed = score_batch_detail(
            (post.text for post in items), backend=config.social_sentiment_backend
        )
        samples = [score for score, _components in detailed]
        components = [parts for _score, parts in detailed]
        weights = [post_weight(post) for post in items]
        total_weight = sum(weights) or 1.0
        weighted = sum(score * weight for score, weight in zip(samples, weights, strict=True))
        scorer_std = (
            sum(sentiment_dispersion(list(parts)) for parts in components) / len(components)
            if components
            else 0.0
        )
        sources = sorted({post.platform for post in items})
        ranked = sorted(items, key=lambda post: post.engagement, reverse=True)
        vectors.append(
            SignalVector(
                ticker=asset.symbol,
                timestamp=isoformat_utc(hour),
                sentiment_score=round(sum(samples) / len(samples), 4),
                article_count=len(items),
                novelty_flag=_novel(items, current=current, window=novelty_window),
                source_count=len(sources),
                sentiment_std=round(sentiment_dispersion(samples), 4),
                scorer_std=round(scorer_std, 4),
                sources=tuple(sources),
                channel="social",
                unique_authors=len({(post.platform, post.author) for post in items}),
                engagement=sum(post.engagement for post in items),
                engagement_weighted_score=round(weighted / total_weight, 4),
                # Keep the vector small: the full post text is in social_posts.
                top_posts=tuple(post.text[:240] for post in ranked[:3]),
            )
        )
    return vectors


__all__ = [
    "SocialDedupe",
    "aggregate_social",
    "cap_per_author",
    "dedupe_posts",
    "post_weight",
]
