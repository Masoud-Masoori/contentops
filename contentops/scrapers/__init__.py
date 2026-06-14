"""Pluggable scraper registry for contentops.

Every scraper implements the `BaseScraper` interface (see `base.py`) and registers
itself by module import. The scheduler + dashboard read the registry and route jobs
through whatever plugin matches a niche source's `type` field.

Add a new platform:
  1. Write `contentops/scrapers/<platform>.py` exposing a subclass of BaseScraper
  2. Register it in the import list below
  3. Reference it in niches.yaml as `- type: <platform>`

No changes to the dispatcher or the scheduler are required. That's the point.
"""
from __future__ import annotations

from .base import (
    BaseScraper,
    ScrapedItem,
    SCRAPER_REGISTRY,
    register_scraper,
    get_scraper,
    available_types,
)

# Import plugins — each registers itself on import.
from . import rss_scraper          # noqa: F401 — registers "rss", "reddit_rss"
from . import hn_scraper           # noqa: F401 — registers "hn"
from . import gh_trending          # noqa: F401 — registers "gh_trending"
from . import twitter_api_io       # noqa: F401 — registers "twitter"
from . import link_ingest          # noqa: F401 — registers "link" (yt-dlp backed universal)
from . import scrapegraphai_scraper  # noqa: F401 — registers "scrapegraphai" (LLM-powered universal, local Qwen3)

__all__ = [
    "BaseScraper", "ScrapedItem", "SCRAPER_REGISTRY",
    "register_scraper", "get_scraper", "available_types",
]
