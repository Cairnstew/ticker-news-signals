"""Offline tests for the typed models."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from ticker_news_signals.models import (
    DataQuality,
    NewsArticle,
    SignalResult,
    SignalVector,
    SocialPost,
)


class TestSignalVector:
    def test_round_trip_to_dict_from_dict(self) -> None:
        vector = SignalVector(
            ticker="ETH_USD",
            timestamp="2026-09-27T14:00:00Z",
            sentiment_score=0.42,
            article_count=7,
            novelty_flag=False,
        )
        data = vector.to_dict()
        assert SignalVector.from_dict(data) == vector

    def test_to_dict_is_json_safe(self) -> None:
        vector = SignalVector(
            ticker="ETH_USD",
            timestamp="2026-09-27T14:00:00Z",
            sentiment_score=-0.1234,
            article_count=3,
            novelty_flag=True,
        )
        # Must round-trip through json.dumps with no coercion helper.
        text = json.dumps(vector.to_dict())
        assert '"ticker": "ETH_USD"' in text or '"ticker":"ETH_USD"' in text
        assert "2026-09-27T14:00:00Z" in text

    def test_shape(self) -> None:
        data = SignalVector(
            ticker="BTC_USD",
            timestamp="2026-09-27T13:00:00Z",
            sentiment_score=0.0,
            article_count=1,
            novelty_flag=False,
        ).to_dict()
        assert sorted(data) == [
            "article_count",
            "novelty_flag",
            "sentiment_score",
            "ticker",
            "timestamp",
        ]

    def test_from_dict_coerces_json_scalars(self) -> None:
        vector = SignalVector.from_dict(
            {
                "ticker": "ETH_USD",
                "timestamp": "2026-09-27T14:00:00Z",
                "sentiment_score": "0.42",
                "article_count": "7",
                "novelty_flag": 1,
            }
        )
        assert vector.sentiment_score == 0.42
        assert vector.article_count == 7
        assert vector.novelty_flag is True


class TestNewsArticle:
    def test_from_gnews_string_publisher(self) -> None:
        article = NewsArticle.from_gnews(
            {
                "title": "Ethereum rallies",
                "description": "Ether climbs on ETF news",
                "published date": "Sun, 27 Sep 2026 14:05:00 GMT",
                "url": "https://example.com/1",
                "publisher": "CoinDesk",
            }
        )
        assert article.title == "Ethereum rallies"
        assert article.publisher == "CoinDesk"
        assert article.url == "https://example.com/1"
        assert article.published_dt is not None
        assert article.published_dt.tzinfo is not None

    def test_from_gnews_dict_publisher(self) -> None:
        article = NewsArticle.from_gnews(
            {
                "title": "Ethereum rallies",
                "published date": "Sun, 27 Sep 2026 14:05:00 GMT",
                "url": "https://example.com/1",
                "publisher": {"title": "CoinDesk", "href": "https://coindesk.com"},
            }
        )
        assert article.publisher == "CoinDesk"

    def test_unparsable_published_date(self) -> None:
        article = NewsArticle.from_gnews(
            {"title": "T", "published date": "2 hours ago", "url": "https://example.com/2"}
        )
        assert article.published_dt is None
        # Falls back to the raw string in the JSON output, never a datetime.
        data = article.to_dict()
        assert data["published_date"] == "2 hours ago"
        json.dumps(data)

    def test_to_dict_is_json_safe(self) -> None:
        article = NewsArticle.from_gnews(
            {
                "title": "Ethereum rallies",
                "description": "Ether climbs on ETF news",
                "url": "https://example.com/1",
            }
        )
        json.dumps(article.to_dict())


class TestSocialPost:
    def test_round_trip(self) -> None:
        post = SocialPost(
            platform="reddit",
            author="u/satoshi",
            text="Bitcoin is back",
            url="https://reddit.com/r/Bitcoin/x",
            posted_at="Sat, 29 Nov 2026 09:41:02 +0000",
            likes=240,
            reposts=3,
            replies=61,
            followers=1200,
            lang="en",
            label="Bullish",
        )
        assert SocialPost.from_dict(post.to_dict()) == post

    def test_engagement_formula(self) -> None:
        post = SocialPost(platform="x", likes=10, reposts=4, replies=2)
        assert post.engagement == 10 + 2 * 4 + 2

    def test_engagement_clamps_negatives(self) -> None:
        assert SocialPost(platform="x", likes=-5, reposts=-1, replies=-2).engagement == 0

    def test_dedupe_key_is_platform_scoped(self) -> None:
        a = SocialPost(platform="reddit", url="https://reddit.com/x?utm=1")
        b = SocialPost(platform="reddit", url="https://reddit.com/x")
        c = SocialPost(platform="bluesky", url="https://reddit.com/x")
        assert a.dedupe_key == b.dedupe_key
        assert a.dedupe_key != c.dedupe_key

    def test_to_dict_is_json_safe(self) -> None:
        json.dumps(SocialPost(platform="bluesky", text="gm").to_dict())

    def test_parses_posted_at(self) -> None:
        post = SocialPost(platform="stocktwits", posted_at="Sat, 29 Nov 2026 09:41:02 +0000")
        assert post.posted_dt is not None
        assert post.posted_dt.tzinfo is not None


class TestSocialSignalVector:
    def test_to_dict_stays_canonical(self) -> None:
        vector = SignalVector(
            ticker="BTC_USD",
            timestamp="2026-11-29T09:00:00Z",
            sentiment_score=-0.1,
            article_count=412,
            novelty_flag=True,
            channel="social",
            unique_authors=301,
            engagement=18422,
            engagement_weighted_score=-0.18,
            top_posts=("Bitcoin is back",),
        )
        assert sorted(vector.to_dict()) == [
            "article_count",
            "novelty_flag",
            "sentiment_score",
            "ticker",
            "timestamp",
        ]

    def test_to_record_carries_channel_and_social_fields(self) -> None:
        vector = SignalVector(
            ticker="BTC_USD",
            timestamp="2026-11-29T09:00:00Z",
            sentiment_score=-0.1,
            article_count=412,
            novelty_flag=True,
            channel="social",
            unique_authors=301,
            engagement=18422,
            engagement_weighted_score=-0.18,
            top_posts=("Bitcoin is back",),
        )
        record = vector.to_record()
        assert record["channel"] == "social"
        assert record["unique_authors"] == 301
        assert record["engagement"] == 18422
        assert record["engagement_weighted_score"] == -0.18
        assert record["top_posts"] == ["Bitcoin is back"]
        assert SignalVector.from_dict(record) == vector

    def test_news_record_has_no_social_fields(self) -> None:
        record = SignalVector(ticker="BTC_USD", timestamp="2026-11-29T09:00:00Z").to_record()
        assert record["channel"] == "news"
        assert "unique_authors" not in record
        assert "top_posts" not in record

    def test_old_record_defaults_to_news(self) -> None:
        rebuilt = SignalVector.from_dict(
            {
                "ticker": "ETH_USD",
                "timestamp": "2026-09-27T14:00:00Z",
                "sentiment_score": 0.42,
                "article_count": 7,
                "novelty_flag": False,
            }
        )
        assert rebuilt.channel == "news"
        assert rebuilt.unique_authors == 0


class TestSocialResult:
    def test_round_trip_with_social_channel(self) -> None:
        result = SignalResult(
            ticker="BTC_USD",
            vectors=[
                SignalVector(
                    ticker="BTC_USD",
                    timestamp="2026-11-29T09:00:00Z",
                    sentiment_score=-0.09,
                    article_count=23,
                    novelty_flag=False,
                )
            ],
            data_quality=DataQuality(),
            generated_at=datetime(2026, 11, 29, 10, tzinfo=UTC),
            query="BTC/USD",
            resolved_symbol="BTC",
            resolved_name="Bitcoin",
            social_vectors=[
                SignalVector(
                    ticker="BTC_USD",
                    timestamp="2026-11-29T09:00:00Z",
                    sentiment_score=-0.11,
                    article_count=412,
                    novelty_flag=True,
                    channel="social",
                    unique_authors=301,
                    engagement=18422,
                    engagement_weighted_score=-0.18,
                    top_posts=("Bitcoin is back",),
                )
            ],
            social_posts=(
                SocialPost(platform="reddit", author="u/satoshi", text="Bitcoin is back"),
            ),
        )
        rebuilt = SignalResult.from_json(result.to_json())
        assert rebuilt == result
        assert rebuilt.social_vectors[0].channel == "social"
        assert rebuilt.social_posts[0].platform == "reddit"

    def test_envelope_always_has_social_arrays(self) -> None:
        result = SignalResult(
            ticker="BTC_USD",
            vectors=[],
            data_quality=DataQuality(),
            generated_at=datetime(2026, 11, 29, 10, tzinfo=UTC),
        )
        data = result.to_dict()
        assert data["social_signals"] == []
        assert data["social_posts"] == []
