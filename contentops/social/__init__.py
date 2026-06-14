"""Social-media browser-puppeteer package.

Each platform module (x.py, instagram.py, linkedin.py, tiktok.py, youtube.py) exposes:
  - post(text, video_path=None, headless=True) → {"url": str, "platform_post_id": str}
  - reply(post_url, text, headless=True) → {"url": str}
  - pull_new_mentions(since_ts=None) → list[dict]
  - pull_new_dms(since_ts=None) → list[dict]

All use `session.ctx_for(platform)` for a persistent Chromium user-data-dir so the
operator signs in once (headful) and Claude reuses the cookies thereafter.

Why browser automation vs official APIs: see `social-media-browser-puppeteer` skill.
Short version: Meta/TikTok APIs are gate-kept (business review takes 2-8 weeks and may
be denied for AI automation). Browser automation works immediately. Same pattern as
Postiz / Buffer / Hootsuite.
"""
from __future__ import annotations

from .session import ctx_for, profile_dir
from . import youtube   # noqa: F401
from . import threads   # noqa: F401
from . import bluesky   # noqa: F401

__all__ = ["ctx_for", "profile_dir", "youtube", "threads", "bluesky"]
