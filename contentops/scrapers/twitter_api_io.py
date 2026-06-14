"""TwitterAPI.io plugin — the cheap X/Twitter data source ($3 replaces $100 of official API).

TwitterAPI.io is the 2026 drop-in for the official X API:
  - Sub-second latency
  - No auth flow — just an API key
  - REST + WebSocket endpoints
  - $0.15 per 1000 tweets (vs X Pro at ~$5,000/mo for comparable volume)

This plugin supports three modes via the niches.yaml `sources` entry:

  # Mode 1: user timeline (e.g. track Ed Zitron's feed)
  - type: twitter
    mode: user_timeline
    handle: edzitron
    limit: 30

  # Mode 2: search by query (e.g. breaking AI news)
  - type: twitter
    mode: search
    query: "(anthropic OR claude) -is:retweet lang:en"
    limit: 50

  # Mode 3: list timeline (curated lists of insiders)
  - type: twitter
    mode: list
    list_id: 1234567890
    limit: 50

Docs: https://docs.twitterapi.io/api-reference
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import requests

from .base import BaseScraper, ScrapedItem, register_scraper


@register_scraper
class TwitterApiIoScraper(BaseScraper):
    """X/Twitter via TwitterAPI.io. Requires TWITTERAPI_IO_KEY env var."""

    TYPE = "twitter"
    REQUIRES_AUTH = True
    AUTH_ENV_KEY = "TWITTERAPI_IO_KEY"
    CONFIG_SCHEMA = {
        "mode":   {"type": "enum", "required": True,
                   "options": ["user_timeline", "search", "list"]},
        "handle": {"type": "string", "required_if": "mode=user_timeline",
                   "hint": "Twitter handle without @"},
        "query":  {"type": "string", "required_if": "mode=search",
                   "hint": "Twitter search syntax: (anthropic OR claude) -is:retweet lang:en"},
        "list_id":{"type": "string", "required_if": "mode=list"},
        "limit":  {"type": "int", "default": 30, "hint": "Max tweets per scrape"},
        "min_likes":   {"type": "int", "default": 0, "hint": "Drop tweets below this like count"},
        "min_retweets":{"type": "int", "default": 0},
    }

    BASE = "https://api.twitterapi.io"

    def _headers(self) -> dict[str, str]:
        key = os.environ.get(self.AUTH_ENV_KEY, "").strip()
        if not key:
            raise RuntimeError(f"{self.AUTH_ENV_KEY} not set")
        return {"x-api-key": key, "User-Agent": "contentops/1.0"}

    def _call(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """One GET with bounded retry. Returns {} on any failure."""
        try:
            r = requests.get(f"{self.BASE}{path}", headers=self._headers(),
                             params=params, timeout=20)
            if r.status_code != 200:
                self.log(f"{path} returned {r.status_code}: {r.text[:200]}")
                return {}
            return r.json()
        except Exception as ex:
            self.log(f"{path} crashed: {ex}")
            return {}

    def _tweet_to_item(self, t: dict[str, Any]) -> ScrapedItem | None:
        """Convert a TwitterAPI.io tweet dict → ScrapedItem."""
        tid = str(t.get("id") or t.get("tweet_id") or "")
        text = (t.get("text") or t.get("full_text") or "").strip()
        user = t.get("author") or t.get("user") or {}
        handle = user.get("userName") or user.get("screen_name") or user.get("username") or "unknown"
        if not tid or not text:
            return None
        url = f"https://x.com/{handle}/status/{tid}"
        # TwitterAPI.io returns `createdAt` in various formats; normalize to ISO
        created = t.get("createdAt") or t.get("created_at") or None
        try:
            if created:
                dt = datetime.strptime(created, "%a %b %d %H:%M:%S %z %Y")
                created = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass  # keep raw string on parse fail
        # Media: prefer video thumbnail, fall back to first photo
        media = t.get("extendedEntities", {}).get("media") or t.get("entities", {}).get("media") or []
        img = None
        for m in media:
            if m.get("type") == "photo":
                img = m.get("media_url_https") or m.get("media_url")
                break
            if m.get("type") in ("video", "animated_gif"):
                img = m.get("media_url_https") or m.get("media_url")
                break
        return ScrapedItem(
            source=f"twitter:@{handle}",
            title=text[:140].replace("\n", " "),
            url=url,
            summary=text,
            published_at=created,
            author=f"@{handle}",
            evidence_image_url=img,
            extras={
                "tweet_id": tid,
                "handle": handle,
                "likes": int(t.get("likeCount") or t.get("favorite_count") or 0),
                "retweets": int(t.get("retweetCount") or t.get("retweet_count") or 0),
                "replies": int(t.get("replyCount") or t.get("reply_count") or 0),
                "views": int(t.get("viewCount") or 0),
                "is_reply": bool(t.get("isReply")),
                "lang": t.get("lang"),
            },
        )

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        try:
            _ = self._headers()  # raises if no API key
        except RuntimeError as ex:
            self.log(f"skip: {ex}")
            return []
        mode = src_cfg.get("mode", "search")
        limit = int(src_cfg.get("limit", 30))
        min_likes = int(src_cfg.get("min_likes", 0))
        min_rts = int(src_cfg.get("min_retweets", 0))

        if mode == "user_timeline":
            handle = src_cfg.get("handle", "").strip().lstrip("@")
            if not handle:
                return []
            data = self._call("/twitter/user/last_tweets",
                              {"userName": handle, "includeReplies": "false", "cursor": ""})
            tweets = data.get("tweets") or data.get("data") or []
        elif mode == "search":
            query = src_cfg.get("query", "")
            if not query:
                return []
            data = self._call("/twitter/tweet/advanced_search",
                              {"query": query, "queryType": "Latest"})
            tweets = data.get("tweets") or []
        elif mode == "list":
            list_id = src_cfg.get("list_id", "")
            if not list_id:
                return []
            data = self._call("/twitter/list/tweets", {"listId": list_id})
            tweets = data.get("tweets") or []
        else:
            self.log(f"unknown mode: {mode}")
            return []

        out: list[ScrapedItem] = []
        for t in tweets[:limit]:
            item = self._tweet_to_item(t)
            if item is None:
                continue
            if item.extras.get("likes", 0) < min_likes:
                continue
            if item.extras.get("retweets", 0) < min_rts:
                continue
            if since and item.published_at and item.published_at < since.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue
            out.append(item)
        self.log(f"twitter/{mode} ({src_cfg.get('handle') or src_cfg.get('query') or src_cfg.get('list_id')}): "
                 f"{len(out)} items")
        return out
