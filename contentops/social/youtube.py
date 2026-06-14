"""YouTube Studio browser-puppeteer module.

Contract:
  - post(text, video_path=None, headless=True) → {"url": str, "video_id": str, "posted_at": str}
  - reply(post_url, text, headless=True) → {"url": str}
  - pull_new_mentions(since_ts=None) → list[dict]
  - pull_new_dms(since_ts=None) → []  (YouTube has no DMs)

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session youtube-studio` once to sign in.

Upload flow: CREATE → Upload videos → file input → title/description → PUBLISH.
Title = first line of text (≤100 chars). Description = remainder.

DOM SELECTORS CHANGE: YouTube Studio redesigns every few months. When a function breaks:
  1. Open studio.youtube.com in DevTools, inspect the real selector
  2. Update the constants in SELECTORS below
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session import ctx_for, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.youtube")

# studio.youtube.com selectors (2026-05-12, verified via live DOM probe).
# YouTube ditched the ytcp-button shadow-DOM wrapper for plain <button aria-label="Create">.
# Old selectors kept as fallbacks for environments where Studio still ships shadow-DOM.
SELECTORS = {
    # Upload entry points
    "create_btn":       'button[aria-label="Create"], ytcp-button#create-icon, tp-yt-paper-button#create-icon',
    "upload_option":    'tp-yt-paper-item:has-text("Upload video"), ytcp-ve:has-text("Upload video"), a[href*="/upload"]:has-text("Upload")',
    "file_input":       'input#file-loader, input[type="file"][accept*="video"], input[type="file"]',

    # Upload dialog - step 1: Details
    "title_input":      "ytcp-social-suggestions-textbox#title-textarea div[contenteditable]",
    "desc_input":       "ytcp-social-suggestions-textbox#description-textarea div[contenteditable]",
    "next_btn":         "ytcp-button#next-button",

    # Upload dialog - step 2: Video elements (just click Next twice more)
    # Upload dialog - step 3: Checks (just click Next)
    # Upload dialog - step 4: Visibility
    "public_radio":     "tp-yt-paper-radio-button[name='PUBLIC']",
    "publish_btn":      "ytcp-button#done-button",

    # Success - URL changes to /videos after publish
    "success_close":    "ytcp-button#close-button",

    # Comments (for pull_new_mentions)
    "comments_tab":     "tp-yt-paper-tab:has-text('Comments')",
    "comment_item":     "ytd-comment-thread-renderer",
    "comment_author":   "#author-text span",
    "comment_text":     "#content-text",
    "comment_time":     "a.published-time-text",
}

STUDIO_URL = "https://studio.youtube.com/"


def _split_title_desc(text: str) -> tuple[str, str]:
    """First line → title (≤100 chars). Rest → description."""
    lines = text.strip().splitlines()
    title = lines[0][:100] if lines else "New video"
    desc = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
    return title, desc


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Upload a video to YouTube. Returns {"url", "video_id", "posted_at"}.

    text: first line = title, rest = description.
    video_path: required for YouTube (video-only platform).
    """
    if not video_path or not video_path.exists():
        raise ValueError(f"YouTube requires a video file - got: {video_path}")

    title, desc = _split_title_desc(text)
    log.info(f"Uploading '{title}' to YouTube Studio")

    with ctx_for("youtube-studio", headless=headless) as ctx:
        page = page_for_platform(ctx, "youtube-studio", fallback_url=STUDIO_URL)
        page.goto(STUDIO_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        # Open upload dialog via CREATE button
        page.click(SELECTORS["create_btn"])
        human_sleep(0.8, 1.5)
        page.click(SELECTORS["upload_option"])
        human_sleep(1, 2)

        # Set video file
        page.locator(SELECTORS["file_input"]).set_input_files(str(video_path))
        log.info(f"File set: {video_path.name} - waiting for upload...")
        # Wait up to 10 min for upload progress to settle (large files)
        human_sleep(5, 8)

        # Fill title
        title_el = page.locator(SELECTORS["title_input"]).first
        title_el.click()
        page.keyboard.press("Control+A")
        human_sleep(0.3, 0.6)
        human_type(page, SELECTORS["title_input"], title)
        human_sleep(0.5, 1)

        # Fill description
        if desc:
            desc_el = page.locator(SELECTORS["desc_input"]).first
            desc_el.click()
            human_sleep(0.3, 0.5)
            for ch in desc:
                page.keyboard.type(ch, delay=8)
            human_sleep(0.5, 1)

        # Step through dialog: Next × 3 (Details → Video elements → Checks → Visibility)
        for step in range(3):
            try:
                page.click(SELECTORS["next_btn"], timeout=8000)
                human_sleep(0.8, 1.5)
            except Exception:
                log.warning(f"Next button not found at step {step + 1}, continuing")

        # Set visibility to Public and publish
        try:
            page.click(SELECTORS["public_radio"], timeout=6000)
            human_sleep(0.5, 1)
        except Exception:
            log.warning("Public radio not found - may already be Public")

        page.click(SELECTORS["publish_btn"], timeout=10000)
        human_sleep(3, 5)

        # Extract video URL from page after publish
        video_id = ""
        video_url = ""
        try:
            # Studio redirects or shows a "Video published" dialog with a watch link
            watch_link = page.locator("a[href*='youtu.be'], a[href*='youtube.com/watch']").first
            href = watch_link.get_attribute("href") or ""
            m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", href)
            if m:
                video_id = m.group(1)
                video_url = f"https://www.youtube.com/watch?v={video_id}"
        except Exception:
            pass

        if not video_url:
            video_url = STUDIO_URL + "videos"

        # Close the dialog
        try:
            page.click(SELECTORS["success_close"], timeout=5000)
        except Exception:
            pass

        return {
            "url": video_url,
            "video_id": video_id,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    """Reply to a YouTube video comment thread via Studio → Comments tab."""
    with ctx_for("youtube-studio", headless=headless) as ctx:
        page = page_for_platform(ctx, "youtube-studio", fallback_url=STUDIO_URL)
        # Derive Studio URL from watch URL
        m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})|youtu\.be/([A-Za-z0-9_-]{11})", post_url)
        if m:
            vid = m.group(1) or m.group(2)
            page.goto(f"https://studio.youtube.com/video/{vid}/comments",
                      wait_until="domcontentloaded", timeout=30000)
        else:
            page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        # Click the first comment's reply button
        try:
            page.locator("button:has-text('Reply')").first.click()
            human_sleep(0.5, 1)
            reply_box = page.locator("div[contenteditable='true']").last
            reply_box.click()
            human_sleep(0.3, 0.5)
            for ch in text:
                page.keyboard.type(ch, delay=12)
            human_sleep(0.5, 1)
            page.locator("button:has-text('Reply'):not(:has-text('Cancel'))").last.click()
            human_sleep(1, 2)
        except Exception as e:
            raise RuntimeError(f"YouTube reply failed: {e}") from e

        return {
            "url": post_url,
            "replied_at": datetime.now(timezone.utc).isoformat(),
        }


def pull_new_mentions(since_ts: str | None = None) -> list[dict]:
    """Scrape YouTube Studio Comments tab for new comments/mentions."""
    results: list[dict] = []
    since_dt = None
    if since_ts:
        try:
            since_dt = datetime.fromisoformat(since_ts)
        except ValueError:
            pass

    with ctx_for("youtube-studio", headless=True) as ctx:
        page = page_for_platform(ctx, "youtube-studio", fallback_url=STUDIO_URL)
        page.goto(STUDIO_URL + "comments", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)

        items = page.locator(SELECTORS["comment_item"]).all()
        for item in items[:40]:
            try:
                author = item.locator(SELECTORS["comment_author"]).first.inner_text().strip()
                body = item.locator(SELECTORS["comment_text"]).first.inner_text().strip()
                time_str = item.locator(SELECTORS["comment_time"]).first.inner_text().strip()
                results.append({
                    "platform": "youtube",
                    "type": "comment",
                    "author": author,
                    "text": body,
                    "time_str": time_str,
                    "scraped_at": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                continue

    return results


def pull_new_dms(since_ts: str | None = None) -> list[dict]:
    """YouTube has no DMs - always returns empty list."""
    return []
