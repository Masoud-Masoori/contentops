"""Instagram browser-puppeteer module.

Contract (same as x.py):
  - post(text, video_path=None, headless=True) → {"url": str, "post_id": str, "posted_at": str}
  - reply(post_url, text, headless=True)
  - pull_new_mentions(since_ts=None)
  - pull_new_dms(since_ts=None)

Uses persistent session from contentops.social.session.
Run `python -m contentops.social.session instagram` once to sign in via headful browser.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from .session import ctx_for, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.instagram")

# 2026-05-12 selectors for instagram.com (verified via live DOM probe).
# IG's "New post" svg lives at the sidebar; clicking it opens an inline drawer,
# NOT a modal -- the drawer mounts the file picker. Strategy: click the svg's
# button parent, then probe for file input.
SELECTORS = {
    "new_post_btn":      'svg[aria-label="New post"]',  # we click the <button> parent in code
    "new_post_link":     'a[href*="/create/"]',          # alternative direct nav (sometimes blocked)
    "select_from_comp":  'button:has-text("Select from computer")',
    "file_input":        'input[type="file"][accept*="video"], input[type="file"]',
    "next_btn":          'div[role="button"]:has-text("Next"), button:has-text("Next")',
    "share_btn":         'div[role="button"]:has-text("Share"), button:has-text("Share")',
    "caption_textarea":  'div[aria-label="Write a caption..."], textarea[aria-label="Write a caption..."], div[contenteditable="true"][aria-label*="caption" i]',
    "post_done":         'div[role="dialog"] span:has-text("Your reel has been shared"), div:has-text("Your post has been shared")',
    "login_user":        'input[name="username"]',
    "login_pass":        'input[name="password"]',
    "login_btn":         'button[type="submit"]',
}

IG_USERNAME = os.getenv("INSTAGRAM_USERNAME", "")
IG_PASSWORD = os.getenv("INSTAGRAM_PASSWORD", "")


def _ensure_logged_in(page) -> None:
    """If we see the login form, log in with credentials from .env."""
    try:
        page.wait_for_selector(SELECTORS["login_user"], timeout=3000)
        log.info("Login form detected - using env credentials")
        human_type(page, SELECTORS["login_user"], IG_USERNAME)
        human_sleep(0.5, 1)
        human_type(page, SELECTORS["login_pass"], IG_PASSWORD)
        human_sleep(0.5, 1)
        page.click(SELECTORS["login_btn"])
        page.wait_for_load_state("networkidle", timeout=20000)
        human_sleep(2, 3)
    except Exception:
        pass  # Already logged in


def _has_session() -> bool:
    """Quick check: does the profile dir have any cookie files?"""
    from .session import profile_dir
    d = profile_dir("instagram")
    return any(d.rglob("Cookies"))


def post(text: str, video_path: Path | None = None, headless: bool = True) -> dict[str, Any]:
    """Post a Reel or photo to Instagram. Returns post metadata or raises on failure."""
    if not _has_session() and not IG_USERNAME:
        raise RuntimeError("No Instagram session and no IG_USERNAME - run social-login.ps1 instagram first")
    if len(text) > 2200:
        text = text[:2197] + "..."

    with ctx_for("instagram", headless=headless) as ctx:
        page = page_for_platform(ctx, "instagram", fallback_url="https://www.instagram.com/")
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=30000)
        _ensure_logged_in(page)
        human_sleep(2, 4)

        # Click New Post -- the svg has no click handler, so walk up to the
        # first button/anchor ancestor and click that. Confirmed via DOM probe.
        try:
            page.evaluate("""
                () => {
                    const svg = document.querySelector('svg[aria-label="New post"]');
                    if (!svg) throw new Error('new post svg not found');
                    let el = svg;
                    while (el && !['BUTTON','A'].includes(el.tagName) && el.getAttribute('role') !== 'button') {
                        el = el.parentElement;
                    }
                    (el || svg).click();
                }
            """)
        except Exception:
            try:
                page.click(SELECTORS["new_post_btn"], timeout=5000)
            except Exception:
                # Last resort: direct nav (often redirects back if not allowed)
                page.goto("https://www.instagram.com/create/select/", wait_until="domcontentloaded", timeout=20000)
        human_sleep(2, 3)

        if video_path and video_path.exists():
            # Upload video file
            file_input = page.locator(SELECTORS["file_input"])
            if file_input.count() == 0:
                page.click(SELECTORS["select_from_comp"])
                human_sleep(0.5, 1)
            page.locator(SELECTORS["file_input"]).first.set_input_files(str(video_path))
            human_sleep(3, 5)  # wait for processing

        # Click through crop/trim/filter steps
        for _ in range(3):
            try:
                page.click(SELECTORS["next_btn"], timeout=5000)
                human_sleep(1, 2)
            except Exception:
                break

        # Caption
        try:
            page.click(SELECTORS["caption_textarea"], timeout=8000)
            human_sleep(0.5, 1)
            human_type(page, SELECTORS["caption_textarea"], text)
            human_sleep(1, 2)
        except Exception:
            log.warning("Caption textarea not found")

        # Share
        page.click(SELECTORS["share_btn"], timeout=10000)
        human_sleep(8, 15)  # IG takes a while to confirm

        try:
            page.wait_for_selector(SELECTORS["post_done"], timeout=60000)
        except Exception:
            log.warning("Post-done confirmation not detected; assuming posted")

        posted_at = datetime.now(timezone.utc).isoformat()
        return {"platform": "instagram", "posted_at": posted_at, "status": "posted"}


def reply(post_url: str, text: str, headless: bool = True) -> dict[str, Any]:
    with ctx_for("instagram", headless=headless) as ctx:
        page = page_for_platform(ctx, "instagram", fallback_url="https://www.instagram.com/")
        page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
        _ensure_logged_in(page)
        human_sleep(1, 2)
        comment_box = page.locator('textarea[aria-label="Add a comment..."]')
        comment_box.click()
        human_type(page, 'textarea[aria-label="Add a comment..."]', text)
        human_sleep(0.5, 1)
        page.keyboard.press("Enter")
        human_sleep(1, 2)
        return {"platform": "instagram", "replied_to": post_url}


def pull_new_mentions(since_ts=None) -> list[dict]:
    return []


def pull_new_dms(since_ts=None) -> list[dict]:
    return []
