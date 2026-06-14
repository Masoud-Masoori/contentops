"""RSS / Reddit-RSS scraper — port of contentops.scraper.scrape_rss to the plugin interface.

Two registered types because the dashboard UX is different:
  - `rss`: arbitrary feed URL (TechCrunch, VentureBeat, Anthropic blog, etc.)
  - `reddit_rss`: just the subreddit name; URL is derived so users don't have to know it
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import feedparser

from .base import BaseScraper, ScrapedItem, register_scraper


def _iso(ts: time.struct_time | None) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", ts)


@register_scraper
class RssScraper(BaseScraper):
    """Generic RSS/Atom feed scraper. Handles TechCrunch, blogs, substack, etc."""

    TYPE = "rss"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "name":  {"type": "string", "required": True, "hint": "Display name for this source"},
        "url":   {"type": "string", "required": True, "hint": "Feed URL (RSS or Atom)"},
        "limit": {"type": "int",    "default": 50, "hint": "Max items per scrape"},
    }

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        name = src_cfg.get("name", "rss")
        url = src_cfg.get("url", "")
        limit = int(src_cfg.get("limit", 50))
        if not url:
            self.log(f"missing url for {name}")
            return []
        try:
            feed = feedparser.parse(url, request_headers={"User-Agent": "contentops/1.0"})
        except Exception as ex:
            self.log(f"parse failed: {name}: {ex}")
            return []
        out: list[ScrapedItem] = []
        for e in feed.entries[:limit]:
            title = (e.get("title") or "").strip()
            link = (e.get("link") or "").strip()
            if not title or not link:
                continue
            pub = _iso(e.get("published_parsed") or e.get("updated_parsed"))
            # Basic "since" filter — trust published_at when present
            if since and pub and pub < since.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue
            # Try to pull an image from <media:thumbnail> / <enclosure> / inline
            img_url = None
            for m in (e.get("media_thumbnail") or []):
                img_url = m.get("url"); break
            if not img_url:
                for enc in (e.get("enclosures") or []):
                    if enc.get("type", "").startswith("image/"):
                        img_url = enc.get("href"); break
            out.append(ScrapedItem(
                source=name,
                title=title,
                url=link,
                summary=(e.get("summary") or "")[:1000],
                published_at=pub,
                author=e.get("author"),
                evidence_image_url=img_url,
                extras={"tags": [t.get("term") for t in (e.get("tags") or [])]},
            ))
        self.log(f"{name}: {len(out)} items")
        return out


@register_scraper
class RedditRssScraper(BaseScraper):
    """Reddit-flavored RSS scraper. Just pass the subreddit name."""

    TYPE = "reddit_rss"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "subreddit": {"type": "string", "required": True, "hint": "e.g. LocalLLaMA, MachineLearning"},
        "limit":     {"type": "int", "default": 50},
    }

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        sub = src_cfg.get("subreddit", "").strip().lstrip("r/")
        if not sub:
            return []
        # Delegate to the generic RSS scraper for the actual parsing
        rss_cfg = {
            "name": f"reddit:r/{sub}",
            "url": f"https://www.reddit.com/r/{sub}/.rss",
            "limit": src_cfg.get("limit", 50),
        }
        items = RssScraper().fetch(rss_cfg, since=since)
        # Add reddit-specific extras
        for it in items:
            it.extras["subreddit"] = sub
        return items
