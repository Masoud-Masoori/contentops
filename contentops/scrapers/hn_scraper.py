"""Hacker News top-stories scraper. Uses the free Firebase API — no auth, no rate limits to speak of."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import requests

from .base import BaseScraper, ScrapedItem, register_scraper


@register_scraper
class HnScraper(BaseScraper):
    """Hacker News top stories. Use `top_n` to limit (default 30 — most signal is in the top-20)."""

    TYPE = "hn"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "top_n":       {"type": "int", "default": 30, "hint": "Number of top stories to fetch"},
        "min_score":   {"type": "int", "default": 0,  "hint": "Drop items below this HN score"},
    }

    API = "https://hacker-news.firebaseio.com/v0"

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        top_n = int(src_cfg.get("top_n", 30))
        min_score = int(src_cfg.get("min_score", 0))
        try:
            ids = requests.get(f"{self.API}/topstories.json", timeout=10).json()[:top_n]
        except Exception as ex:
            self.log(f"topstories fetch failed: {ex}")
            return []
        out: list[ScrapedItem] = []
        for i in ids:
            try:
                it = requests.get(f"{self.API}/item/{i}.json", timeout=10).json() or {}
            except Exception:
                continue
            title = (it.get("title") or "").strip()
            if not title:
                continue
            score = int(it.get("score") or 0)
            if score < min_score:
                continue
            url = (it.get("url") or f"https://news.ycombinator.com/item?id={i}").strip()
            pub = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(it["time"])) if it.get("time") else None
            if since and pub and pub < since.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue
            out.append(ScrapedItem(
                source="hn",
                title=title,
                url=url,
                summary=f"score={score} comments={it.get('descendants', 0)}",
                published_at=pub,
                author=it.get("by"),
                extras={
                    "score": score,
                    "comments": int(it.get("descendants") or 0),
                    "hn_id": i,
                },
            ))
        self.log(f"hn: {len(out)} items (top_n={top_n}, min_score={min_score})")
        return out
