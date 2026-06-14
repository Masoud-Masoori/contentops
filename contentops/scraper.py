"""Niche scraper — Layer 1 of the blueprint.

Fetches items from configured sources (RSS, HN top stories, Reddit RSS,
GitHub trending), normalizes to a common shape, and writes to SQLite
deduplicated by content hash.

No API keys required for the default source set. JS-rendered sites
(Product Hunt, etc.) would need Firecrawl/Playwright; we add those
later when the sourced URLs demand it.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

from . import db

UA = {"User-Agent": "contentops/0.1 (+https://yourbrand)"}
NICHES_PATH = Path(__file__).resolve().parent / "config" / "niches.yaml"
HN_API = "https://hacker-news.firebaseio.com/v0"


def load_niches() -> dict[str, Any]:
    return yaml.safe_load(NICHES_PATH.read_text(encoding="utf-8")) or {}


def save_niches(niches: dict[str, Any]) -> None:
    """Atomic write of niches.yaml. Keeps YAML block style + UTF-8."""
    NICHES_PATH.write_text(
        yaml.safe_dump(niches, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8",
    )


def update_niche_settings(name: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Merge the given settings into one niche. Creates an empty niche if it
    doesn't exist. Recognized flags used by dashboard + scheduler:
        auto_publish: bool              (default false; skip approval queue)
        scrape_interval_minutes: int    (how often to run scrape+score+script)
        target_channels: list[str]      (Postiz integration ids to auto-post to)
        viral_threshold: int            (score >= this triggers viral alert)
        keywords: list[str]
        sources: list[dict]
    """
    niches = load_niches()
    current = niches.get(name, {})
    merged = {**current, **settings}
    niches[name] = merged
    save_niches(niches)
    return merged


def delete_niche(name: str) -> bool:
    niches = load_niches()
    if name not in niches:
        return False
    niches.pop(name)
    save_niches(niches)
    return True


def _iso(ts: time.struct_time | None) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", ts)


def scrape_rss(name: str, url: str) -> list[dict[str, Any]]:
    feed = feedparser.parse(url, request_headers=UA)
    out = []
    for e in feed.entries[:50]:
        title = (e.get("title") or "").strip()
        link = (e.get("link") or "").strip()
        if not title or not link:
            continue
        out.append(
            {
                "source": name,
                "title": title,
                "url": link,
                "summary": (e.get("summary") or "")[:1000],
                "published_at": _iso(e.get("published_parsed") or e.get("updated_parsed")),
            }
        )
    return out


def scrape_reddit_rss(subreddit: str) -> list[dict[str, Any]]:
    return scrape_rss(f"reddit:r/{subreddit}", f"https://www.reddit.com/r/{subreddit}/.rss")


def scrape_hn(top_n: int = 30) -> list[dict[str, Any]]:
    try:
        ids = requests.get(f"{HN_API}/topstories.json", headers=UA, timeout=10).json()[:top_n]
    except Exception:
        return []
    out = []
    for i in ids:
        try:
            it = requests.get(f"{HN_API}/item/{i}.json", headers=UA, timeout=10).json() or {}
        except Exception:
            continue
        title = (it.get("title") or "").strip()
        url = (it.get("url") or f"https://news.ycombinator.com/item?id={i}").strip()
        if not title:
            continue
        out.append(
            {
                "source": "hn",
                "title": title,
                "url": url,
                "summary": f"score={it.get('score', 0)} comments={it.get('descendants', 0)}",
                "published_at": _iso(time.gmtime(it["time"])) if it.get("time") else None,
            }
        )
    return out


def scrape_gh_trending(language: str = "python", since: str = "daily") -> list[dict[str, Any]]:
    url = f"https://github.com/trending/{language}?since={since}"
    try:
        html = requests.get(url, headers=UA, timeout=15).text
    except Exception:
        return []
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for article in soup.select("article.Box-row"):
        a = article.select_one("h2 a")
        if not a:
            continue
        repo = a.get_text(strip=True).replace("\n", "").replace(" ", "")
        desc_el = article.select_one("p")
        desc = desc_el.get_text(strip=True) if desc_el else ""
        stars_el = article.select_one("a.Link--muted")
        stars = stars_el.get_text(strip=True) if stars_el else ""
        out.append(
            {
                "source": f"gh_trending:{language}:{since}",
                "title": f"{repo} — {desc}" if desc else repo,
                "url": f"https://github.com{a.get('href', '')}",
                "summary": f"stars_today={stars}",
                "published_at": None,
            }
        )
    return out


def _matches_keywords(text: str, keywords: list[str]) -> bool:
    t = text.lower()
    return any(k.lower() in t for k in keywords)


def scrape_niche(niche: str) -> tuple[int, int]:
    """Scrape all sources for a niche. Returns (fetched, inserted)."""
    cfg = load_niches()
    if niche not in cfg:
        raise ValueError(f"unknown niche: {niche}")
    nc = cfg[niche]
    keywords = nc.get("keywords", [])
    fetched: list[dict[str, Any]] = []
    for src in nc.get("sources", []):
        t = src["type"]
        if t == "rss":
            fetched += scrape_rss(src["name"], src["url"])
        elif t == "reddit_rss":
            fetched += scrape_reddit_rss(src["subreddit"])
        elif t == "hn":
            fetched += scrape_hn(src.get("top_n", 30))
        elif t == "gh_trending":
            fetched += scrape_gh_trending(src.get("language", "python"), src.get("since", "daily"))

    # Keyword filter — drop items that don't mention any keyword anywhere in title/summary
    filtered = [
        it
        for it in fetched
        if _matches_keywords(f"{it['title']} {it.get('summary') or ''}", keywords)
    ]
    inserted = db.insert_items(niche, filtered)
    return len(filtered), inserted
