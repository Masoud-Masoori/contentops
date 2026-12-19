"""Read X timelines, search results and lists via the TwitterAPI.io interface.

Set BLIPBIRD_API_KEY for paid reads. The legacy TWITTERAPI_IO_KEY is only
sent to its original host. This scraper reads one page per source and applies
the limit locally. It does not authorize publishing.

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

Docs: https://blipbird.com/docs/twitterapi-io
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import requests

from .base import BaseScraper, ScrapedItem, register_scraper


@register_scraper
class TwitterApiIoScraper(BaseScraper):
    """Read-only X source with provider-specific credentials."""

    TYPE = "twitter"
    REQUIRES_AUTH = True
    AUTH_ENV_KEY = "BLIPBIRD_API_KEY"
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

    def _call(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch one page without forwarding credentials to a different host."""
        key = os.environ.get(self.AUTH_ENV_KEY, "").strip()
        base = "https://api.blipbird.com" if key else self.BASE
        if not key:
            key = os.environ.get("TWITTERAPI_IO_KEY", "").strip()
        if not key:
            self.log("skip: set BLIPBIRD_API_KEY for X reads")
            return {}
        try:
            r = requests.get(f"{base}{path}", params=params, timeout=20,
                             headers={"x-api-key": key, "User-Agent": "contentops/1.0"},
                             allow_redirects=False)
            if r.status_code != 200:
                self.log(f"{path} returned {r.status_code}")
                return {}
            data = r.json()
            if (not isinstance(data, dict) or data.get("error")
                    or data.get("status") in ("error", "failed")):
                self.log(f"{path} returned an API error")
                return {}
            return data
        except (requests.RequestException, ValueError) as ex:
            self.log(f"{path} failed: {type(ex).__name__}")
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
        media = (t.get("extendedEntities") or {}).get("media") or (t.get("entities") or {}).get("media") or []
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
        elif mode == "search":
            query = src_cfg.get("query", "")
            if not query:
                return []
            data = self._call("/twitter/tweet/advanced_search",
                              {"query": query, "queryType": "Latest"})
        elif mode == "list":
            list_id = src_cfg.get("list_id", "")
            if not list_id:
                return []
            data = self._call("/twitter/list/tweets", {"listId": list_id})
        else:
            self.log(f"unknown mode: {mode}")
            return []

        tweets = data.get("tweets", data.get("data"))
        if isinstance(tweets, dict):
            tweets = tweets.get("tweets")
        if not isinstance(tweets, list):
            return []

        out: list[ScrapedItem] = []
        for t in tweets[:limit]:
            if not isinstance(t, dict):
                continue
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
