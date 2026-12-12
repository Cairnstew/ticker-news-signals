"""Bluesky provider — keyless public post search over the AT Protocol.

The public AppView exposes ``app.bsky.feed.searchPosts`` without credentials.
The search is keyword-based, so the provider filters results again with the
resolved ticker's whole-word terms (the same rule the RSS provider uses) to
drop posts that merely mention a different asset.

Bluesky is a *social* source: posts carry engagement counts, not publisher
provenance, so this provider declares only ``Capability.SOCIAL`` and returns
:class:`~ticker_news_signals.models.SocialPost` values.
"""

from __future__ import annotations

from typing import Any, ClassVar

from ..capabilities import Capability
from ..models import SocialPost
from ..resolve import ResolvedTicker
from .base import NewsProvider

#: Public AppView search endpoint (no auth required).
SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"

#: The endpoint's hard per-request ceiling.
MAX_LIMIT = 100


def _post_url(handle: str, uri: str) -> str:
    """Convert an AT-URI (``at://did/app.bsky.feed.post/rkey``) to a web URL."""
    rkey = uri.rsplit("/", 1)[-1] if uri else ""
    if handle and rkey:
        return f"https://bsky.app/profile/{handle}/post/{rkey}"
    return ""


def _lang(record: dict[str, Any]) -> str:
    langs = record.get("langs")
    if isinstance(langs, list) and langs:
        return str(langs[0] or "")
    return str(record.get("lang") or "")


class BlueskyProvider(NewsProvider):
    """Searches public Bluesky posts for the resolved ticker."""

    name: ClassVar[str] = "bluesky"
    supports: ClassVar[frozenset[Capability]] = frozenset({Capability.SOCIAL})

    @classmethod
    def available(cls, config) -> tuple[bool, str | None]:
        if config.bluesky_enabled:
            return True, None
        return False, "disabled (set TNS_BLUESKY=1 to enable Bluesky)"

    @classmethod
    def rate_limit_rpm(cls, config) -> int:
        return min(config.rate_limit_rpm, 30)

    def fetch_social(self, asset: ResolvedTicker, *, max_results: int) -> tuple[SocialPost, ...]:
        query = asset.search_query
        limit = max(1, min(max_results, MAX_LIMIT))
        cache_key = f"bluesky:social:{query}:{limit}"
        cached = self.ctx.cached(cache_key, self.ctx.config.social_cache_ttl)
        was_cached = cached is not None
        if cached is None:
            self.ctx.throttle()
            cached = self.ctx.http.get_json(
                SEARCH_URL,
                params={"q": query, "limit": limit, "sort": "latest"},
            )
            self.ctx.remember(cache_key, cached, self.ctx.config.social_cache_ttl)

        posts: list[SocialPost] = []
        raw_posts = cached.get("posts") if isinstance(cached, dict) else None
        for entry in raw_posts or ():
            if not isinstance(entry, dict):
                continue
            record_raw = entry.get("record")
            record: dict[str, Any] = record_raw if isinstance(record_raw, dict) else {}
            author_raw = entry.get("author")
            author: dict[str, Any] = author_raw if isinstance(author_raw, dict) else {}
            handle = str(author.get("handle") or author.get("did") or "")
            text = str(record.get("text") or "")
            embed_raw = entry.get("embed")
            embed: dict[str, Any] = embed_raw if isinstance(embed_raw, dict) else {}
            external_raw = embed.get("external")
            external: dict[str, Any] = external_raw if isinstance(external_raw, dict) else {}
            if not text:
                text = str(external.get("title") or external.get("description") or "")
            if not text or not asset.matches(text):
                continue
            uri = str(entry.get("uri") or "")
            posts.append(
                SocialPost(
                    platform=self.name,
                    author=handle,
                    text=text,
                    url=_post_url(handle, uri),
                    posted_at=str(record.get("createdAt") or entry.get("indexedAt") or ""),
                    likes=int(entry.get("likeCount") or 0),
                    reposts=int(entry.get("repostCount") or 0) + int(entry.get("quoteCount") or 0),
                    replies=int(entry.get("replyCount") or 0),
                    lang=_lang(record),
                )
            )
            if len(posts) >= max_results:
                break

        self.ctx.record(
            "bluesky:social",
            source=self.name,
            url=SEARCH_URL,
            cached=was_cached,
            article_count=len(posts),
        )
        return tuple(posts)


__all__ = ["MAX_LIMIT", "SEARCH_URL", "BlueskyProvider"]
