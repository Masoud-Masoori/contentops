"""BaseScraper — the pluggable interface every scraper plugin implements.

Design goals:
  - Any new platform is a SINGLE file drop-in (no changes to scheduler or dispatcher)
  - Plugins declare their config schema so the dashboard can render appropriate UI
  - Output is a typed dict shape so downstream (virality scorer, news-to-video) doesn't
    need per-platform special cases
  - Errors are bounded: a crashing plugin never takes down the scheduler

Plugin contract:

    class MyScraper(BaseScraper):
        TYPE = "my_platform"          # matches `type:` in niches.yaml
        REQUIRES_AUTH = False         # if True, dashboard shows an API-key field
        CONFIG_SCHEMA = {             # JSON-schema-ish dict for dashboard UI
            "handle": {"type": "string", "required": True},
            "limit": {"type": "int", "default": 20},
        }

        def fetch(self, src_cfg: dict, since: datetime | None) -> list[ScrapedItem]:
            # Return NEW items since `since`. Implementations dedupe upstream.
            ...

Any plugin may also call `self.log(msg)` to write to the scraper-specific log
so dashboard-side diagnostics can trace what happened without Claude having
to read giant transcripts.
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar


SCRAPE_LOGS_DIR = Path(__file__).resolve().parents[2] / "data" / "scrape_logs"
SCRAPE_LOGS_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class ScrapedItem:
    """Normalized shape for every source. Downstream code only sees this.

    Why `extras` is a dict: each platform has unique signals (Twitter has `retweet_count`,
    HN has `score`, etc). Virality scoring and entity extraction can use these when present,
    but they don't appear in the core contract so a missing field never breaks a consumer.
    """
    source: str              # e.g. "twitter:elonmusk", "reddit:r/LocalLLaMA", "hn"
    title: str
    url: str
    summary: str = ""
    published_at: str | None = None   # ISO-8601 UTC
    author: str | None = None
    evidence_image_url: str | None = None   # best single image for hero (og:image, thumb)
    extras: dict[str, Any] = field(default_factory=dict)   # per-platform signals

    def content_hash(self) -> str:
        """Stable hash for deduplication. URL alone is too brittle (tracking params)."""
        import hashlib
        key = f"{self.source}|{self.title.strip().lower()}|{self.url.split('?', 1)[0]}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


class BaseScraper(ABC):
    """All plugins inherit from this. Registration is automatic via
    `register_scraper(cls)` in the plugin's module-level code."""

    TYPE: ClassVar[str] = ""                      # must be set per plugin
    REQUIRES_AUTH: ClassVar[bool] = False         # dashboard shows API-key field if True
    AUTH_ENV_KEY: ClassVar[str] = ""              # env var name the plugin reads
    CONFIG_SCHEMA: ClassVar[dict[str, Any]] = {}  # dashboard UI schema

    def __init__(self) -> None:
        self._logger = logging.getLogger(f"scraper.{self.TYPE or 'unnamed'}")

    @abstractmethod
    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        """Return items from this source newer than `since`. Empty list on error.

        Implementations should NOT raise — bounded-error is a pipeline invariant.
        Caller handles deduplication via `ScrapedItem.content_hash()`.
        """
        raise NotImplementedError

    def log(self, msg: str) -> None:
        """Write one line to this plugin's dated log file. Cheap, fire-and-forget."""
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        date = time.strftime("%Y-%m-%d")
        log_path = SCRAPE_LOGS_DIR / f"{self.TYPE}_{date}.log"
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{now}] {msg}\n")
        except OSError:
            pass  # Never let logging kill a scrape


# ─────────────────────── registry ─────────────────────────────────────────────

SCRAPER_REGISTRY: dict[str, type[BaseScraper]] = {}


def register_scraper(cls: type[BaseScraper]) -> type[BaseScraper]:
    """Decorator / function to register a scraper. Idempotent — re-register is fine.

    Plugins call this at module-level so the scheduler finds them on import."""
    if not cls.TYPE:
        raise ValueError(f"{cls.__name__} must set TYPE class-var")
    SCRAPER_REGISTRY[cls.TYPE] = cls
    return cls


def get_scraper(type_name: str) -> BaseScraper | None:
    """Instantiate a scraper by its TYPE name. Returns None if unknown."""
    cls = SCRAPER_REGISTRY.get(type_name)
    if cls is None:
        return None
    return cls()


def available_types() -> list[dict[str, Any]]:
    """Return [{type, requires_auth, auth_env_key, config_schema}] for dashboard UI."""
    return [
        {
            "type": cls.TYPE,
            "requires_auth": cls.REQUIRES_AUTH,
            "auth_env_key": cls.AUTH_ENV_KEY,
            "config_schema": cls.CONFIG_SCHEMA,
            "docstring": (cls.__doc__ or "").strip().split("\n")[0] if cls.__doc__ else "",
        }
        for cls in SCRAPER_REGISTRY.values()
    ]
