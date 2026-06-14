"""Bluesky browser-puppeteer module.

Contract:
  - post(text, video_path=None, headless=True) → {"url": str, "post_id": str, "posted_at": str}
  - reply(post_url, text, headless=True) → {"url": str}
  - pull_new_mentions(since_ts=None) → list[dict]
  - pull_new_dms(since_ts=None) → list[dict]

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session bluesky` once to sign in.

Caption limit: 300 chars (AT Protocol spec, enforced server-side).

Note: Bluesky also has a public AT Protocol API (no OAuth app approval needed,
just username + app password). If browser posting becomes unreliable, consider
switching to AT Protocol — set BLUESKY_HANDLE + BLUESKY_APP_PASSWORD in .env.

DOM SELECTORS CHANGE: bsky.app updates frequently (React SPA). When a function breaks:
  1. Open bsky.app in DevTools, inspect the real selector
  2. Update the constants in SELECTORS below
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session import ctx_for, human_sleep, human_type

log = logging.getLogger("contentops.social.bluesky")

# bsky.app selectors (2026-04)
SELECTORS = {
    # Compose
    "compose_btn":      'a[aria-label="Compose"], button[aria-label="Compose post"], div[aria-label="Compose post"]',
    "compose_textarea": 'div[data-testid="composeTextInput"] div[contenteditable], div[contenteditable][aria-label*="compose" i]',
    "file_input":       'input[type="file"][accept*="video"], input[type="file"]',
    "attach_btn":       'button[aria-label*="Add image" i], button[aria-label*="Add video" i], div[aria-label*="video" i]',
    "post_btn":         'button[aria-label="Publish post"], button[data-testid="composerPublishBtn"]',

    # Post detection (skeet URL pattern: /profile/*/post/*)
    "post_success":     'div[data-testid="feedItem"]',

    # Notifications / mentions
    "notifs_tab":       'a[href="/notifications"], a[aria-label="Notifications"]',
    "notif_item":       'div[data-testid="notification"]',
    "notif_author":     'a[data-testid="profileHeaderHandle"], span[data-testid="linkifyText"]',
    "notif_text":       'div[data-testid="postText"]',
    "notif_time":       'a[href*="/post/"] time, time',

    # DMs (Bluesky DM tab launched 2024)
    "dms_tab":          'a[href="/messages"], a[aria-label="Messages"]',
    "dm_thread":        'div[data-testid="chatItem"]',
    "dm_sender":        'span[data-testid="chatItemDisplayName"]',
    "dm_preview":       'span[data-testid="chatItemLastMessage"]',
}

BSKY_URL = "https://bsky.app/"
CAPTION_LIMIT = 300


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Publish a Bluesky post (skeet). Returns {"url", "post_id", "posted_at"}."""
    if len(text) > CAPTION_LIMIT:
        log.warning(f"Bluesky caption truncated ({len(text)} → {CAPTION_LIMIT})")
        text = text[:CAPTION_LIMIT - 1] + "…"

    with ctx_for("bluesky", headless=headless) as ctx:
        page = ctx.new_page()
        page.goto(BSKY_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        # Open compose
        page.click(SELECTORS["compose_btn"])
        human_sleep(1, 1.5)

        # Type text
        textarea = page.locator(SELECTORS["compose_textarea"]).first
        textarea.click()
        human_sleep(0.4, 0.8)
        for ch in text:
            page.keyboard.type(ch, delay=15)
        human_sleep(0.8, 1.5)

        # Attach video if provided
        if video_path and video_path.exists():
            try:
                page.click(SELECTORS["attach_btn"], timeout=5000)
                human_sleep(0.5, 1)
                page.locator(SELECTORS["file_input"]).set_input_files(str(video_path))
                log.info(f"Attaching {video_path.name} to Bluesky post")
                human_sleep(6, 12)
            except Exception as e:
                log.warning(f"Media attach failed: {e}")

        # Publish
        page.click(SELECTORS["post_btn"])
        human_sleep(2, 4)

        # Extract post URL (bsky.app/profile/<handle>/post/<rkey>)
        post_url = BSKY_URL
        post_id = ""
        try:
            import re
            # Composer closes on success — look for the skeet URL in current page or history
            page.wait_for_load_state("networkidle", timeout=8000)
            m = re.search(r"/profile/[^/]+/post/([a-z2-7]{13})", page.url)
            if m:
                post_id = m.group(1)
                post_url = page.url
        except Exception:
            pass

        return {
            "url": post_url,
            "post_id": post_id,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    """Reply to a Bluesky post."""
    if len(text) > CAPTION_LIMIT:
        text = text[:CAPTION_LIMIT - 1] + "…"

    with ctx_for("bluesky", headless=headless) as ctx:
        page = ctx.new_page()
        page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        try:
            page.locator('button[aria-label="Reply"], div[aria-label="Reply"]').first.click()
            human_sleep(0.8, 1.5)
            reply_box = page.locator(SELECTORS["compose_textarea"]).last
            reply_box.click()
            human_sleep(0.3, 0.5)
            for ch in text:
                page.keyboard.type(ch, delay=15)
            human_sleep(0.5, 1)
            page.locator(SELECTORS["post_btn"]).last.click()
            human_sleep(2, 3)
        except Exception as e:
            raise RuntimeError(f"Bluesky reply failed: {e}") from e

        return {
            "url": post_url,
            "replied_at": datetime.now(timezone.utc).isoformat(),
        }


def pull_new_mentions(since_ts: str | None = None) -> list[dict]:
    """Scrape Bluesky Notifications tab for mentions."""
    results: list[dict] = []

    with ctx_for("bluesky", headless=True) as ctx:
        page = ctx.new_page()
        page.goto(BSKY_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(1.5, 2.5)

        try:
            page.click(SELECTORS["notifs_tab"], timeout=8000)
            human_sleep(1.5, 2.5)
        except Exception:
            log.warning("Could not navigate to Notifications tab")
            return results

        items = page.locator(SELECTORS["notif_item"]).all()
        for item in items[:40]:
            try:
                author = item.locator(SELECTORS["notif_author"]).first.inner_text().strip()
                body = ""
                try:
                    body = item.locator(SELECTORS["notif_text"]).first.inner_text().strip()
                except Exception:
                    pass
                time_str = ""
                try:
                    time_str = item.locator(SELECTORS["notif_time"]).first.get_attribute("datetime") or ""
                except Exception:
                    pass
                results.append({
                    "platform": "bluesky",
                    "type": "mention",
                    "author": author,
                    "text": body,
                    "time_str": time_str,
                    "scraped_at": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                continue

    return results


def pull_new_dms(since_ts: str | None = None) -> list[dict]:
    """Scrape Bluesky Messages tab."""
    results: list[dict] = []

    with ctx_for("bluesky", headless=True) as ctx:
        page = ctx.new_page()
        page.goto(BSKY_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(1.5, 2)

        try:
            page.click(SELECTORS["dms_tab"], timeout=8000)
            human_sleep(1.5, 2)
        except Exception:
            return results

        threads = page.locator(SELECTORS["dm_thread"]).all()
        for thread in threads[:20]:
            try:
                sender = thread.locator(SELECTORS["dm_sender"]).first.inner_text().strip()
                preview = thread.locator(SELECTORS["dm_preview"]).first.inner_text().strip()
                results.append({
                    "platform": "bluesky",
                    "type": "dm",
                    "author": sender,
                    "text": preview,
                    "scraped_at": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                continue

    return results
