"""Offline tests for the keyless social providers (Bluesky, Mastodon).

Network is mocked with ``respx``; no test touches a real timeline.
"""

from __future__ import annotations

import httpx
import pytest
from ticker_news_signals.cache import MemoryCache
from ticker_news_signals.config import Config
from ticker_news_signals.http import HttpClient
from ticker_news_signals.providers.base import ProviderContext
from ticker_news_signals.providers.bluesky import SEARCH_URL, BlueskyProvider
from ticker_news_signals.providers.mastodon import MastodonProvider
from ticker_news_signals.resolve import resolve_ticker


def _ctx(config: Config, http: HttpClient) -> ProviderContext:
    return ProviderContext(config=config, http=http, cache=MemoryCache())


def _fast_config(**overrides) -> Config:
    return Config(cache_enabled=True, cache_ttl=300, rate_limit_rpm=1000, **overrides)


_BLUESKY_PAYLOAD = {
    "posts": [
        {
            "uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz",
            "author": {"handle": "trader.bsky.social"},
            "record": {
                "text": "Bitcoin looks strong above 60k",
                "createdAt": "2026-11-29T09:41:02.000Z",
                "langs": ["en"],
            },
            "likeCount": 12,
            "repostCount": 3,
            "replyCount": 4,
            "quoteCount": 1,
            "indexedAt": "2026-11-29T09:41:03.000Z",
        },
        {
            "uri": "at://did:plc:abc/app.bsky.feed.post/other",
            "author": {"handle": "unrelated.bsky.social"},
            "record": {"text": "Ethereum looks strong", "createdAt": "2026-11-29T09:40:00.000Z"},
        },
    ]
}


class TestBlueskyProvider:
    def test_available_respects_config(self) -> None:
        assert BlueskyProvider.available(_fast_config(bluesky_enabled=True)) == (True, None)
        ok, reason = BlueskyProvider.available(_fast_config(bluesky_enabled=False))
        assert ok is False
        assert reason is not None and "TNS_BLUESKY" in reason

    @pytest.mark.respx()
    def test_parses_and_filters_to_ticker(self, respx_mock) -> None:
        respx_mock.get(SEARCH_URL, params={"q": "Bitcoin", "limit": 10, "sort": "latest"}).mock(
            return_value=httpx.Response(200, json=_BLUESKY_PAYLOAD)
        )
        config = _fast_config()
        http = HttpClient(config=config)
        provider = BlueskyProvider(_ctx(config, http))

        posts = provider.fetch_social(resolve_ticker("BTC"), max_results=10)
        assert len(posts) == 1
        post = posts[0]
        assert post.platform == "bluesky"
        assert post.author == "trader.bsky.social"
        assert post.text == "Bitcoin looks strong above 60k"
        assert post.url == "https://bsky.app/profile/trader.bsky.social/post/3kxyz"
        assert (post.likes, post.reposts, post.replies) == (12, 4, 4)
        assert post.lang == "en"
        assert post.posted_dt is not None
        assert "bluesky:social" in provider.ctx.provenance
        http.close()

    @pytest.mark.respx()
    def test_empty_search_is_explained_not_fatal(self, respx_mock) -> None:
        respx_mock.get(SEARCH_URL, params={"q": "Bitcoin", "limit": 10, "sort": "latest"}).mock(
            return_value=httpx.Response(200, json={"posts": []})
        )
        config = _fast_config()
        http = HttpClient(config=config)
        provider = BlueskyProvider(_ctx(config, http))
        assert provider.fetch_social(resolve_ticker("BTC"), max_results=10) == ()
        assert provider.ctx.provenance["bluesky:social"].article_count == 0
        http.close()


_MASTODON_STATUS = {
    "id": "1",
    "created_at": "2026-11-29T09:41:02.000Z",
    "url": "https://mastodon.test/@trader/1",
    "content": "<p>Bitcoin is <strong>pumping</strong> today</p>",
    "language": "en",
    "favourites_count": 5,
    "reblogs_count": 2,
    "replies_count": 1,
    "quotes_count": 1,
    "account": {"acct": "trader@mastodon.test", "username": "trader"},
}


class TestMastodonProvider:
    def test_available_respects_config(self) -> None:
        assert MastodonProvider.available(
            _fast_config(mastodon_enabled=True, mastodon_instances=("mastodon.test",))
        ) == (True, None)
        ok, reason = MastodonProvider.available(_fast_config(mastodon_enabled=False))
        assert ok is False
        assert reason is not None and "TNS_MASTODON" in reason
        ok, reason = MastodonProvider.available(
            _fast_config(mastodon_enabled=True, mastodon_instances=())
        )
        assert ok is False
        assert reason is not None and "INSTANCES" in reason

    @pytest.mark.respx()
    def test_parses_tag_timelines_and_strips_html(self, respx_mock) -> None:
        for tag in ("btc", "bitcoin"):
            respx_mock.get(
                f"https://mastodon.test/api/v1/timelines/tag/{tag}", params={"limit": 10}
            ).mock(return_value=httpx.Response(200, json=[_MASTODON_STATUS]))
        config = _fast_config(mastodon_instances=("mastodon.test",))
        http = HttpClient(config=config)
        provider = MastodonProvider(_ctx(config, http))

        posts = provider.fetch_social(resolve_ticker("BTC"), max_results=10)
        # The same status appears on both tags; the provider returns each fetch,
        # and the social dedupe collapses them later.
        assert len(posts) == 2
        post = posts[0]
        assert post.platform == "mastodon:mastodon.test"
        assert post.author == "trader@mastodon.test"
        assert post.text == "Bitcoin is pumping today"
        assert (post.likes, post.reposts, post.replies) == (5, 3, 1)
        assert post.lang == "en"
        assert post.posted_dt is not None
        assert "mastodon:social:mastodon.test:btc" in provider.ctx.provenance
        http.close()

    @pytest.mark.respx()
    def test_one_tag_failure_is_recorded_not_fatal(self, respx_mock) -> None:
        respx_mock.get("https://mastodon.test/api/v1/timelines/tag/btc", params={"limit": 10}).mock(
            return_value=httpx.Response(500)
        )
        respx_mock.get(
            "https://mastodon.test/api/v1/timelines/tag/bitcoin", params={"limit": 10}
        ).mock(return_value=httpx.Response(200, json=[_MASTODON_STATUS]))
        config = _fast_config(mastodon_instances=("mastodon.test",), max_retries=0)
        http = HttpClient(config=config)
        provider = MastodonProvider(_ctx(config, http))

        posts = provider.fetch_social(resolve_ticker("BTC"), max_results=10)
        assert len(posts) == 1
        assert any("btc" in e.source for e in provider.ctx.errors)
        assert any("btc" in m.field for m in provider.ctx.missing)
        http.close()
