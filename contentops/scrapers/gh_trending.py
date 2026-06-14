"""GitHub Trending HTML scraper. No API for /trending, so we parse the page HTML."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import requests
from bs4 import BeautifulSoup

from .base import BaseScraper, ScrapedItem, register_scraper


@register_scraper
class GhTrendingScraper(BaseScraper):
    """GitHub trending repos for a language, daily/weekly/monthly."""

    TYPE = "gh_trending"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "language": {"type": "string", "default": "python", "hint": "python, rust, go, javascript, ..."},
        "since":    {"type": "enum", "default": "daily", "options": ["daily", "weekly", "monthly"]},
    }

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        language = src_cfg.get("language", "python")
        since_window = src_cfg.get("since", "daily")
        url = f"https://github.com/trending/{language}?since={since_window}"
        try:
            r = requests.get(url, headers={"User-Agent": "contentops/1.0"}, timeout=15)
            r.raise_for_status()
        except Exception as ex:
            self.log(f"fetch failed: {ex}")
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out: list[ScrapedItem] = []
        for article in soup.select("article.Box-row"):
            a = article.select_one("h2 a")
            if not a:
                continue
            repo = a.get_text(strip=True).replace("\n", "").replace(" ", "")
            desc_el = article.select_one("p")
            desc = desc_el.get_text(strip=True) if desc_el else ""
            stars_el = article.select_one("a.Link--muted")
            stars_today = stars_el.get_text(strip=True) if stars_el else ""
            out.append(ScrapedItem(
                source=f"gh_trending:{language}:{since_window}",
                title=f"{repo} — {desc}" if desc else repo,
                url=f"https://github.com{a.get('href', '')}",
                summary=f"stars_today={stars_today}",
                extras={"repo": repo, "language": language, "stars_today_str": stars_today},
            ))
        self.log(f"gh_trending:{language}:{since_window} {len(out)} repos")
        return out
