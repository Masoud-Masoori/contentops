"""Threads browser-puppeteer module.

Contract:
  - post(text, video_path=None, headless=True) → {"url": str, "post_id": str, "posted_at": str}
  - reply(post_url, text, headless=True) → {"url": str}
  - pull_new_mentions(since_ts=None) → list[dict]
  - pull_new_dms(since_ts=None) → []  (Threads has no DMs)

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session threads` once to sign in.

Caption limit: 500 chars (Meta Threads API spec, confirmed 2026-04).

DOM SELECTORS CHANGE: Threads redesigns frequently. When a function breaks:
  1. Open threads.net in DevTools, inspect the real selector
  2. Update the constants in SELECTORS below
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session import ctx_for, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.threads")

# threads.net / threads.com selectors (2026-05-12, verified via live DOM probe)
# Threads migrated from threads.net to threads.com mid-2026. Both still resolve.
SELECTORS = {
    # Compose entry - the "Create" SVG in the left sidebar, OR the empty composer
    # at the top of the feed (Threads has both; either path mounts the editor).
    "compose_btn":      'svg[aria-label="Create"], svg[aria-label="New thread"], div[aria-label="Empty text field. Type to compose a new post."]',
    # Editor: confirmed by probe -- aria-label on the empty composer is stable.
    # Fallback chain to handle layout variations (modal vs inline).
    "compose_textarea": 'div[aria-label="Empty text field. Type to compose a new post."], div[contenteditable="true"][data-lexical-editor], div[role="textbox"][contenteditable="true"], p[data-lexical-editor]',
    "file_input":       'input[type="file"][accept*="video"], input[type="file"]',
    "attach_media_btn": 'svg[aria-label="Attach media"], svg[aria-label="Attach"], div[role="button"]:has-text("Attach")',
    # Submit: probe confirmed two visible <div role=button> with text "Post"
    # (one in the modal, one in the sidebar). We target the one near the editor.
    "post_btn":         'div[role="button"]:has-text("Post"):not(:has-text("ed"))',  # excludes "Posted"

    # Post detection
    "post_link":        'a[href*="/t/"], a[href*="/post/"]',

    # Activity / mentions
    "activity_tab":     'a[href*="/activity"], svg[aria-label="Activity"]',
    "mention_item":     'div[data-pressable-container] div:has(span:has-text("mentioned you"))',
    "mention_author":   'span[dir="auto"] > a, a[role="link"] span',
    "mention_text":     'span[dir="auto"]:not(:has(a))',
    "mention_time":     'time, span[data-testid="created-at"]',
}

# 2026-05 redirect: threads.net -> threads.com. Both work but .com is canonical.
THREADS_URL = "https://www.threads.com/"
CAPTION_LIMIT = 500


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Publish a Thread. Returns {"url", "post_id", "posted_at"}."""
    if len(text) > CAPTION_LIMIT:
        log.warning(f"Threads caption truncated ({len(text)} → {CAPTION_LIMIT})")
        text = text[:CAPTION_LIMIT - 1] + "..."

    with ctx_for("threads", headless=headless) as ctx:
        page = page_for_platform(ctx, "threads", fallback_url=THREADS_URL)
        page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        # Open compose
        page.click(SELECTORS["compose_btn"])
        human_sleep(1, 2)

        # Type text
        textarea = page.locator(SELECTORS["compose_textarea"]).first
        textarea.click()
        human_sleep(0.5, 1)
        for ch in text:
            page.keyboard.type(ch, delay=15)
        human_sleep(0.8, 1.5)

        # Attach video if provided
        if video_path and video_path.exists():
            try:
                page.click(SELECTORS["attach_media_btn"], timeout=5000)
                human_sleep(0.5, 1)
                page.locator(SELECTORS["file_input"]).set_input_files(str(video_path))
                log.info(f"Attaching {video_path.name} to Thread")
                human_sleep(8, 15)  # wait for upload processing
            except Exception as e:
                log.warning(f"Media attach failed: {e}")

        # Post
        page.click(SELECTORS["post_btn"])
        human_sleep(2, 4)

        # Extract post URL
        post_url = THREADS_URL
        post_id = ""
        try:
            page.wait_for_url(lambda u: "/t/" in u, timeout=10000)
            post_url = page.url
            m = __import__("re").search(r"/t/([A-Za-z0-9_-]+)", post_url)
            if m:
                post_id = m.group(1)
        except Exception:
            pass

        return {
            "url": post_url,
            "post_id": post_id,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    """Reply to a Thread post."""
    if len(text) > CAPTION_LIMIT:
        text = text[:CAPTION_LIMIT - 1] + "..."

    with ctx_for("threads", headless=headless) as ctx:
        page = page_for_platform(ctx, "threads", fallback_url=THREADS_URL)
        page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        try:
            # Click reply icon under the post
            page.locator('svg[aria-label="Reply"], div[role="button"]:has-text("Reply")').first.click()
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
            raise RuntimeError(f"Threads reply failed: {e}") from e

        return {
            "url": post_url,
            "replied_at": datetime.now(timezone.utc).isoformat(),
        }


def pull_new_mentions(since_ts: str | None = None) -> list[dict]:
    """Scrape Threads Activity tab for mentions."""
    results: list[dict] = []

    with ctx_for("threads", headless=True) as ctx:
        page = page_for_platform(ctx, "threads", fallback_url=THREADS_URL)
        page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(1.5, 2.5)

        try:
            page.click(SELECTORS["activity_tab"], timeout=8000)
            human_sleep(1.5, 2.5)
        except Exception:
            log.warning("Could not navigate to Activity tab")
            return results

        items = page.locator(SELECTORS["mention_item"]).all()
        for item in items[:30]:
            try:
                author = item.locator(SELECTORS["mention_author"]).first.inner_text().strip()
                body = item.locator(SELECTORS["mention_text"]).first.inner_text().strip()
                time_str = ""
                try:
                    time_str = item.locator(SELECTORS["mention_time"]).first.get_attribute("datetime") or \
                               item.locator(SELECTORS["mention_time"]).first.inner_text().strip()
                except Exception:
                    pass
                results.append({
                    "platform": "threads",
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
    """Threads has no DMs - always returns empty list."""
    return []
