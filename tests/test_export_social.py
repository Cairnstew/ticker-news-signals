"""Offline tests for the social export resource."""

from __future__ import annotations

from datetime import UTC, datetime

from ticker_news_signals import export
from ticker_news_signals.models import (
    DataQuality,
    SignalResult,
    SignalVector,
    SocialPost,
)


def _result() -> SignalResult:
    return SignalResult(
        ticker="BTC_USD",
        vectors=[],
        data_quality=DataQuality(),
        generated_at=datetime(2026, 11, 29, 12, tzinfo=UTC),
        query="BTC/USD",
        resolved_symbol="BTC",
        resolved_name="Bitcoin",
        social_vectors=[
            SignalVector(
                ticker="BTC_USD",
                timestamp="2026-11-29T11:00:00Z",
                sentiment_score=-0.1,
                article_count=2,
                novelty_flag=True,
                channel="social",
                source_count=1,
                sources=("bluesky",),
                engagement=42,
                engagement_weighted_score=-0.2,
            )
        ],
        social_posts=(SocialPost(platform="bluesky", author="alice", text="gm"),),
    )


def test_schema_version_is_three() -> None:
    assert export.SCHEMA_VERSION == "ticker-news-signals/3"


def test_social_extractor_forces_the_channel(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_fetch(ticker, lookback_hours, **kwargs):
        captured.update(kwargs)
        captured["ticker"] = ticker
        captured["lookback_hours"] = lookback_hours
        return _result()

    monkeypatch.setattr("ticker_news_signals.pipeline.fetch_result", fake_fetch)
    document = export.extract(None, "social", ticker="BTC/USD", lookback_hours=24)

    assert captured["include_social"] is True
    assert captured["ticker"] == "BTC/USD"
    assert captured["lookback_hours"] == 24
    assert document["social_signals"][0]["channel"] == "social"
    assert document["social_signals"][0]["engagement"] == 42
    assert document["social_posts"][0]["platform"] == "bluesky"


def test_result_envelope_includes_social_arrays(monkeypatch) -> None:
    monkeypatch.setattr(
        "ticker_news_signals.pipeline.fetch_result",
        lambda *args, **kwargs: _result(),
    )
    document = export.extract(None, "result", ticker="BTC/USD", lookback_hours=1)
    assert len(document["social_signals"]) == 1
    assert document["social_posts"][0]["author"] == "alice"
