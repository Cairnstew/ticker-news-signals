"""Offline tests for the social channel: dedupe, weighting and aggregation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ticker_news_signals.config import Config
from ticker_news_signals.models import SocialPost
from ticker_news_signals.resolve import resolve_ticker
from ticker_news_signals.social import (
    aggregate_social,
    cap_per_author,
    dedupe_posts,
    post_weight,
)

NOW = datetime(2026, 11, 29, 12, 30, tzinfo=UTC)
ASSET = resolve_ticker("BTC")


def _config(**overrides) -> Config:
    return Config(cache_enabled=False, social_sentiment_backend="vader", **overrides)


def _post(
    text: str,
    *,
    minute: int = 20,
    platform: str = "reddit",
    author: str = "u/a",
    likes: int = 0,
    reposts: int = 0,
    replies: int = 0,
) -> SocialPost:
    return SocialPost(
        platform=platform,
        author=author,
        text=text,
        url=f"https://example.com/{author}/{minute}",
        posted_at=f"2026-11-29T12:{minute:02d}:00Z",
        likes=likes,
        reposts=reposts,
        replies=replies,
    )


class TestDedupe:
    def test_same_platform_url_collapses(self) -> None:
        a = _post("Bitcoin rallies", author="u/a")
        b = _post("Bitcoin rallies", author="u/b")
        b.url = a.url + "?utm_source=feed"
        result = dedupe_posts([a, b])
        assert result.posts == [a]
        assert result.duplicates_removed == 1

    def test_cross_platform_copies_are_not_collapsed(self) -> None:
        a = _post("Bitcoin rallies", platform="reddit", author="u/a")
        b = _post("Bitcoin rallies", platform="bluesky", author="alice")
        result = dedupe_posts([a, b])
        assert len(result.posts) == 2
        assert result.duplicates_removed == 0

    def test_same_text_with_different_urls_collapses_within_platform(self) -> None:
        a = _post("Bitcoin rallies", author="u/a")
        b = _post("Bitcoin rallies", author="u/b")
        assert a.url != b.url
        result = dedupe_posts([a, b])
        assert result.posts == [a]
        assert result.duplicates_removed == 1


class TestWeighting:
    def test_engagement_weight_is_monotonic(self) -> None:
        quiet = _post("Bitcoin", likes=0)
        loud = _post("Bitcoin", likes=10_000, reposts=2_000, replies=1_000)
        assert post_weight(loud) > post_weight(quiet) == 1.0

    def test_author_cap_keeps_highest_engagement(self) -> None:
        posts = [
            _post("one", minute=1, likes=1),
            _post("two", minute=2, likes=50),
            _post("three", minute=3, likes=10),
        ]
        kept = cap_per_author(posts, limit=2)
        assert {post.text for post in kept} == {"two", "three"}

    def test_author_cap_is_per_platform(self) -> None:
        posts = [
            _post("r1", platform="reddit", author="same", likes=1),
            _post("r2", platform="reddit", author="same", likes=2),
            _post("b1", platform="bluesky", author="same", likes=3),
        ]
        kept = cap_per_author(posts, limit=1)
        assert len(kept) == 2


class TestAggregate:
    def test_empty_posts_yield_no_vectors(self) -> None:
        assert (
            aggregate_social(
                [],
                asset=ASSET,
                current=NOW,
                cutoff=NOW - timedelta(hours=1),
                config=_config(),
            )
            == []
        )

    def test_engagement_weighting_moves_the_social_signal(self) -> None:
        # Same hour, one calm positive post and one high-engagement negative
        # post. The plain mean stays near neutral; the weighted score follows
        # the loud post.
        positive = _post("Bitcoin is excellent and wonderful", minute=10, likes=0)
        negative = _post("Bitcoin is terrible and awful", minute=20, likes=50_000, reposts=5_000)
        vectors = aggregate_social(
            [positive, negative],
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(),
        )
        assert len(vectors) == 1
        vector = vectors[0]
        assert vector.channel == "social"
        assert vector.article_count == 2
        assert vector.unique_authors == 1  # same author, capped at 3 but both kept
        assert vector.engagement_weighted_score < vector.sentiment_score
        assert vector.engagement > 0

    def test_author_cap_applies_per_hour(self) -> None:
        posts = [
            _post(f"Bitcoin post {i}", minute=i, author="u/spam", likes=i) for i in range(1, 6)
        ]
        vectors = aggregate_social(
            posts,
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(social_max_posts_per_author=2),
        )
        assert vectors[0].article_count == 2
        assert vectors[0].unique_authors == 1
        assert vectors[0].top_posts[0] == "Bitcoin post 5"

    def test_old_posts_are_excluded_and_future_is_clamped(self) -> None:
        old = _post("Bitcoin old", minute=1)
        old.posted_at = "2026-11-28T01:00:00Z"
        future = _post("Bitcoin future", minute=20)
        future.posted_at = "2026-11-30T01:00:00Z"
        vectors = aggregate_social(
            [old, future],
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(),
        )
        assert len(vectors) == 1
        assert vectors[0].timestamp == "2026-11-29T12:00:00Z"
        assert vectors[0].article_count == 1

    def test_novelty_uses_social_window(self) -> None:
        recent = _post("Bitcoin now", minute=29)
        vectors = aggregate_social(
            [recent],
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(social_novelty_minutes=5),
        )
        assert vectors[0].novelty_flag is True

    def test_platform_coverage_is_reported(self) -> None:
        posts = [
            _post("Bitcoin one", platform="reddit", author="u/a"),
            _post("Bitcoin two", platform="bluesky", author="alice"),
        ]
        vector = aggregate_social(
            posts,
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(),
        )[0]
        assert vector.source_count == 2
        assert vector.sources == ("bluesky", "reddit")

    def test_top_posts_are_bounded(self) -> None:
        long = _post("Bitcoin " + "x" * 500, likes=10)
        vector = aggregate_social(
            [long],
            asset=ASSET,
            current=NOW,
            cutoff=NOW - timedelta(hours=1),
            config=_config(),
        )[0]
        assert len(vector.top_posts[0]) == 240
