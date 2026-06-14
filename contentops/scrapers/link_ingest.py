"""Universal-link plugin — yt-dlp backed. Takes ANY URL and extracts:
  - Title, uploader, duration, upload date
  - Best thumbnail
  - Full description / captions (when available, via --write-auto-sub equivalent)
  - View/like counts
  - Best-quality MP4 (when download=True)

Supported out-of-the-box (via yt-dlp): YouTube, TikTok, Instagram Reels/Posts, Twitter videos,
LinkedIn posts, Facebook, Reddit videos, Vimeo, SoundCloud, podcast RSS audio, and ~1000 more.

Modes in niches.yaml:

  # Mode 1: explicit URL list — a manually curated watchlist
  - type: link
    urls:
      - https://www.youtube.com/@Fireship/videos
      - https://www.tiktok.com/@dtc_newsletter
      - https://x.com/alexhormozi

  # Mode 2: single URL to deeply ingest (e.g. user drops a URL and wants a video made)
  - type: link
    url: https://www.youtube.com/watch?v=XYZ
    ingest_full: true   # download video + transcript for deep processing

When `ingest_full: true`, the plugin downloads the MP4 + auto-subs to data/ingests/<hash>/
so the news-to-video pipeline can use them as hero content (e.g. quote-clip of a CEO saying
something, with caption burn-in matching the original).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import BaseScraper, ScrapedItem, register_scraper


INGEST_ROOT = Path(__file__).resolve().parents[2] / "data" / "ingests"
INGEST_ROOT.mkdir(parents=True, exist_ok=True)


@register_scraper
class LinkIngestScraper(BaseScraper):
    """yt-dlp backed universal URL → item extractor. Use for watchlists + ad-hoc ingests."""

    TYPE = "link"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "urls":        {"type": "list[string]", "hint": "Channel/profile URLs to watch (batch mode)"},
        "url":         {"type": "string", "hint": "Single URL to ingest (one-shot mode)"},
        "ingest_full": {"type": "bool", "default": False,
                        "hint": "Download MP4 + transcript for deep processing"},
        "playlist_limit": {"type": "int", "default": 10,
                        "hint": "Max items per playlist/channel scrape"},
    }

    def _ytdlp_info(self, url: str, download: bool = False, max_items: int = 10) -> list[dict[str, Any]]:
        """One yt-dlp call. Returns a list of entry dicts (possibly 1 if single-video URL).
        Bounded errors — returns [] on any failure so a bad URL can't kill the scheduler.
        """
        try:
            import yt_dlp
        except ImportError:
            self.log("yt-dlp not installed — pip install yt-dlp")
            return []
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": not download,
            "playlistend": max_items,
            # Anti-rate-limit hygiene: lie about UA, sleep between requests
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "sleep_interval_requests": 0.5,
            "extract_flat": not download,  # shallow scrape for watchlists
            # Auto-sub grab when downloading, for transcript-rich content
            "writesubtitles": download,
            "writeautomaticsub": download,
            "subtitleslangs": ["en", "en-US", "en-GB"],
            "subtitlesformat": "vtt",
        }
        if download:
            # Download to ingest dir keyed by video id
            import hashlib
            url_hash = hashlib.sha256(url.encode()).hexdigest()[:12]
            out_dir = INGEST_ROOT / url_hash
            out_dir.mkdir(parents=True, exist_ok=True)
            opts["paths"] = {"home": str(out_dir)}
            opts["outtmpl"] = "%(id)s.%(ext)s"
            # Cap quality so we don't grab 4k for a 60s clip
            opts["format"] = "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=download)
        except Exception as ex:
            self.log(f"yt-dlp failed on {url[:80]}: {ex}")
            return []
        if not info:
            return []
        # Playlist / channel returns entries list; single video returns the dict itself
        if info.get("_type") in ("playlist", "multi_video") or info.get("entries"):
            return list(info.get("entries") or [])[:max_items]
        return [info]

    def _entry_to_item(self, e: dict[str, Any], base_url: str) -> ScrapedItem | None:
        """Convert a yt-dlp entry → ScrapedItem."""
        title = (e.get("title") or e.get("fulltitle") or "").strip()
        url = e.get("webpage_url") or e.get("url") or base_url
        if not title or not url:
            return None
        # Thumbnail: prefer best-quality; yt-dlp sorts so last is highest res
        thumbs = e.get("thumbnails") or []
        img = thumbs[-1]["url"] if thumbs else e.get("thumbnail")
        # Timestamp: yt-dlp's `upload_date` is YYYYMMDD; normalize to ISO
        pub = None
        if e.get("upload_date"):
            ud = e["upload_date"]
            if len(ud) == 8:
                pub = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}T00:00:00Z"
        elif e.get("timestamp"):
            pub = datetime.fromtimestamp(e["timestamp"], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Source label: use the extractor name for traceability
        extractor = e.get("extractor_key") or e.get("extractor") or "link"
        handle = e.get("uploader") or e.get("channel") or e.get("uploader_id") or "unknown"
        return ScrapedItem(
            source=f"{extractor.lower()}:{handle}",
            title=title,
            url=url,
            summary=(e.get("description") or "")[:1500],
            published_at=pub,
            author=e.get("uploader") or e.get("channel"),
            evidence_image_url=img,
            extras={
                "duration_s": e.get("duration"),
                "views": e.get("view_count"),
                "likes": e.get("like_count"),
                "comment_count": e.get("comment_count"),
                "extractor": extractor,
                "video_id": e.get("id"),
                "channel_id": e.get("channel_id") or e.get("uploader_id"),
                # When downloaded, record the local path so downstream can use it
                "local_path": e.get("requested_downloads", [{}])[0].get("filepath")
                              if e.get("requested_downloads") else None,
            },
        )

    def fetch(self, src_cfg: dict[str, Any], since: datetime | None = None) -> list[ScrapedItem]:
        urls = src_cfg.get("urls") or ([src_cfg["url"]] if src_cfg.get("url") else [])
        if not urls:
            return []
        ingest_full = bool(src_cfg.get("ingest_full", False))
        limit = int(src_cfg.get("playlist_limit", 10))
        out: list[ScrapedItem] = []
        for u in urls:
            entries = self._ytdlp_info(u, download=ingest_full, max_items=limit)
            for e in entries:
                item = self._entry_to_item(e, base_url=u)
                if item is None:
                    continue
                if since and item.published_at and item.published_at < since.strftime("%Y-%m-%dT%H:%M:%SZ"):
                    continue
                out.append(item)
            # Be kind to origin servers — small gap between URLs
            if len(urls) > 1:
                time.sleep(1.0)
        self.log(f"link-ingest: {len(urls)} urls → {len(out)} items (ingest_full={ingest_full})")
        return out
