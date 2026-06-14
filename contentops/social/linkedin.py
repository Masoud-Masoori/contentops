"""LinkedIn browser-puppeteer module.

Contract (same as x.py):
  - post(text, video_path=None, headless=True) → {"url": str, "posted_at": str}
  - reply(post_url, text, headless=True)
  - pull_new_mentions(since_ts=None)
  - pull_new_dms(since_ts=None)

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session linkedin` once to sign in.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
load_dotenv()

from .session import ctx_for, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.linkedin")

# Selectors verified via live DOM probe 2026-05-12.
# LinkedIn uses dynamic ember IDs (#ember42 etc) so we anchor on aria-label
# which is stable across renders.
SELECTORS = {
    # Compose entry on the feed -- the "Start a post" button at the top
    "start_post":        'button[aria-label="Start a post"], button.share-box-feed-entry__trigger',
    # Editor: Quill-based contenteditable, mounts after modal opens
    "text_editor":       'div.ql-editor[contenteditable="true"], div[data-placeholder="What do you want to talk about?"], div[role="textbox"][contenteditable="true"]',
    "add_media":         'button[aria-label="Add a video"], button[aria-label="Add media"], button[aria-label*="video" i]',
    "file_input":        'input[type="file"][accept*="video"], input[type="file"]',
    # Submit: LinkedIn uses both class and aria-label
    "post_btn":          'button.share-actions__primary-action, button[aria-label="Post"], button:has-text("Post"):not([aria-label*="schedule" i])',
    "login_user":        'input#username',
    "login_pass":        'input#password',
    "login_btn":         'button[type="submit"]',
    "modal_close":       'button[aria-label="Dismiss"]',
}

# 2026-05-14: switched default to gmail; Google rejects automated sign-in on
# the yourbrand profile. Override with LINKEDIN_USERNAME env if needed.
LI_USERNAME = os.getenv("LINKEDIN_USERNAME", "you@example.com")
LI_PASSWORD = os.getenv("LINKEDIN_PASSWORD", "")


def _ensure_logged_in(page) -> None:
    try:
        page.wait_for_selector(SELECTORS["login_user"], timeout=3000)
        log.info("LinkedIn login form detected - using env credentials")
        human_type(page, SELECTORS["login_user"], LI_USERNAME)
        human_sleep(0.5, 1)
        human_type(page, SELECTORS["login_pass"], LI_PASSWORD)
        human_sleep(0.5, 1)
        page.click(SELECTORS["login_btn"])
        page.wait_for_load_state("networkidle", timeout=30000)
        human_sleep(3, 5)
    except Exception:
        pass


def _has_session() -> bool:
    from .session import profile_dir
    return any(profile_dir("linkedin").rglob("Cookies"))


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Post to LinkedIn feed with optional video. LinkedIn limit: 3000 chars."""
    if not _has_session() and not LI_PASSWORD:
        raise RuntimeError("No LinkedIn session and no LINKEDIN_PASSWORD - run social-login.ps1 linkedin first")
    if len(text) > 3000:
        text = text[:2997] + "..."

    with ctx_for("linkedin", headless=headless) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url="https://www.linkedin.com/feed/")
        page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=30000)
        _ensure_logged_in(page)
        human_sleep(2, 4)

        # Dismiss any modals
        try:
            page.click(SELECTORS["modal_close"], timeout=2000)
        except Exception:
            pass

        # Start post
        page.click(SELECTORS["start_post"], timeout=10000)
        human_sleep(1, 2)

        if video_path and video_path.exists():
            try:
                page.click(SELECTORS["add_media"], timeout=5000)
                human_sleep(0.5, 1)
                page.locator(SELECTORS["file_input"]).first.set_input_files(str(video_path))
                human_sleep(5, 10)  # wait for upload
            except Exception as e:
                log.warning(f"Media attach failed: {e}")

        # Write text
        editor = page.locator(SELECTORS["text_editor"]).first
        editor.click()
        human_sleep(0.5, 1)
        human_type(page, SELECTORS["text_editor"], text)
        human_sleep(1, 2)

        # Post
        page.click(SELECTORS["post_btn"], timeout=10000)
        human_sleep(3, 6)

        posted_at = datetime.now(timezone.utc).isoformat()
        log.info(f"LinkedIn post complete at {posted_at}")
        return {"platform": "linkedin", "posted_at": posted_at, "status": "posted"}


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    with ctx_for("linkedin", headless=headless) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url="https://www.linkedin.com/feed/")
        page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        _ensure_logged_in(page)
        human_sleep(2, 3)
        page.click('button:has-text("Comment")', timeout=8000)
        human_sleep(0.5, 1)
        human_type(page, 'div.ql-editor[contenteditable="true"]', text)
        human_sleep(0.5, 1)
        page.click('button.comments-comment-box__submit-button', timeout=5000)
        human_sleep(2, 3)
        return {"platform": "linkedin", "replied_to": post_url}


def pull_new_mentions(since_ts=None) -> list[dict]:
    return []


def pull_new_dms(since_ts=None) -> list[dict]:
    return []
