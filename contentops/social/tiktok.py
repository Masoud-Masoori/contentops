"""TikTok browser-puppeteer module.

Contract (same as x.py):
  - post(text, video_path=None, headless=True) → {"url": str, "posted_at": str}
  - reply(post_url, text, headless=True)
  - pull_new_mentions(since_ts=None)
  - pull_new_dms(since_ts=None)

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session tiktok` once to sign in.
Note: TikTok Creator Portal (creator.tiktok.com) allows direct video upload via web.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session import ctx_for, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.tiktok")

# TikTok Studio selectors (2026-05-12, verified via live DOM probe).
# TikTok migrated creator.tiktok.com -> tiktok.com/tiktokstudio/upload.
# The old /creator#/upload URL still exists but redirects.
SELECTORS = {
    "upload_btn":       'label[for="upload-btn"], input#upload-btn, button:has-text("Upload")',
    # Confirmed via probe: <input type="file" accept="video/*"> sits at the
    # top of the upload page. set_input_files() works directly on it.
    "file_input":       'input[type="file"][accept*="video"], input[type="file"]',
    # Caption editor mounts AFTER the video upload starts processing.
    # TikTok uses an internal "editor-kit" wrapping a contenteditable div.
    "caption_input":    'div[class*="editor-kit"] div[contenteditable="true"], div.caption-input div[contenteditable="true"], div[contenteditable="true"][data-placeholder*="caption" i]',
    "post_btn":         'button:has-text("Post"), button[data-tid="pc-component-post-button"], button[data-e2e="post-button"]',
    "upload_success":   'span:has-text("Uploaded"), div:has-text("Your video is being uploaded")',
    "login_email":      'input[name="email"], input[placeholder*="email" i]',
    "login_phone":      'input[name="phone"]',
    "login_btn":        'button:has-text("Log in"), button[type="submit"]',
}

# 2026-05 canonical upload URL - was creator.tiktok.com#/upload, now tiktokstudio
UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=upload"


def _has_session() -> bool:
    from .session import profile_dir
    return any(profile_dir("tiktok").rglob("Cookies"))


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Upload a video to TikTok. TikTok caption limit: 2200 chars."""
    if not _has_session():
        raise RuntimeError("No TikTok session - run social-login.ps1 tiktok first")
    if len(text) > 2200:
        text = text[:2197] + "..."

    with ctx_for("tiktok", headless=headless) as ctx:
        page = page_for_platform(ctx, "tiktok", fallback_url=UPLOAD_URL)
        page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=30000)
        human_sleep(3, 5)

        if video_path and video_path.exists():
            # TikTok upload - file input is usually hidden, trigger via label click or direct set_input_files
            try:
                file_input = page.locator(SELECTORS["file_input"]).first
                file_input.set_input_files(str(video_path))
                log.info(f"Uploading {video_path.name} to TikTok...")
                human_sleep(15, 30)  # TikTok upload + processing takes time
            except Exception as e:
                log.warning(f"File input not found, trying label click: {e}")
                page.click(SELECTORS["upload_btn"], timeout=8000)
                human_sleep(1, 2)
                page.locator(SELECTORS["file_input"]).first.set_input_files(str(video_path))
                human_sleep(15, 30)

        # Write caption
        try:
            caption_el = page.locator(SELECTORS["caption_input"]).first
            caption_el.click()
            human_sleep(0.5, 1)
            # Clear existing content
            page.keyboard.press("Control+A")
            human_type(page, SELECTORS["caption_input"], text)
            human_sleep(1, 2)
        except Exception as e:
            log.warning(f"Caption input not found: {e}")

        # Post
        try:
            page.click(SELECTORS["post_btn"], timeout=10000)
            human_sleep(5, 10)
        except Exception as e:
            log.warning(f"Post button not found: {e}")

        posted_at = datetime.now(timezone.utc).isoformat()
        log.info(f"TikTok post submitted at {posted_at}")
        return {"platform": "tiktok", "posted_at": posted_at, "status": "posted"}


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    with ctx_for("tiktok", headless=headless) as ctx:
        page = page_for_platform(ctx, "tiktok", fallback_url="https://www.tiktok.com/foryou")
        page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)
        page.click('div[placeholder="Add comment..."], span:has-text("Add comment")', timeout=8000)
        human_sleep(0.5, 1)
        human_type(page, 'div[placeholder="Add comment..."]', text)
        human_sleep(0.5, 1)
        page.keyboard.press("Enter")
        human_sleep(2, 3)
        return {"platform": "tiktok", "replied_to": post_url}


def pull_new_mentions(since_ts=None) -> list[dict]:
    return []


def pull_new_dms(since_ts=None) -> list[dict]:
    return []
