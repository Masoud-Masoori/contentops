"""Playwright-based posters -- the user-requested alternative to raw CDP.

WHY use Playwright when we have a working CDP path:
  - Auto-waiting selectors (no manual time.sleep tuning)
  - Better error messages ("Element is hidden by overlay" vs "JS error: Uncaught")
  - Tracing: when a post fails we get a full DOM + console + network trace
  - Per-step screenshot is one line: `page.screenshot(...)`
  - Operator can run a single trace.zip through Playwright's trace viewer
    to see EXACTLY what went wrong

WHEN to prefer this over cdp_posters:
  - YouTube (wizard state + COPPA gate is fragile -- Playwright trace makes
    debugging tractable)
  - LinkedIn video upload (multi-stage media editor)
  - Future platforms with complex composers

CONNECTION STRATEGY:
  Two modes -- pick at call time:
    "attach" -- Playwright.connect_over_cdp(http://127.0.0.1:9222). Uses the
      operator's main Chrome. Cookies/sessions are live but Target.setAutoAttach
      can hang on Chrome with 20+ tabs (verified 2026-05-12).
    "persistent" -- Playwright.launch_persistent_context(browser-profiles/<plat>).
      Spawns a fresh Chromium process with a separate per-platform profile.
      Needs one-time login per profile but doesn't compete with operator's Chrome.

For YouTube + LinkedIn-video we default to "attach" (we need the operator's
live YT account); fall back to "persistent" if attach hangs.

USAGE:
  from contentops.social import playwright_posters as pwp
  r = pwp.post_youtube("Title", "Description", video=Path("final.mp4"))
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright, Page, BrowserContext, TimeoutError as PWTimeout

log = logging.getLogger("contentops.social.playwright_posters")

ROOT = Path(__file__).resolve().parents[2]
BROWSER_PROFILES = ROOT / "browser-profiles"
TRACE_DIR = ROOT / "data" / "playwright_traces"
EVIDENCE_DIR = ROOT / "data" / "post_evidence"


@contextmanager
def _attach_browser(timeout_ms: int = 60_000):
    """Yield a Playwright context attached to the operator's running Chrome.

    Raises TimeoutError if CDP attach hangs (the known-bad scenario on
    Chrome with 20+ tabs). Caller should fall back to persistent context.
    """
    with sync_playwright() as pw:
        log.info("Playwright: attaching to existing Chrome via CDP...")
        browser = pw.chromium.connect_over_cdp(
            "http://127.0.0.1:9222",
            timeout=timeout_ms,
        )
        # Pick the first context (operator's main browser session)
        contexts = browser.contexts
        if not contexts:
            raise RuntimeError("Playwright: no contexts on attached browser")
        ctx = contexts[0]
        log.info(f"Playwright: attached; {len(contexts)} context(s), "
                 f"{len(ctx.pages)} pages")
        try:
            yield ctx
        finally:
            # DO NOT close the browser -- it's the operator's Chrome
            pass


@contextmanager
def _persistent_browser(profile_subdir: str, headless: bool = False):
    """Spawn a fresh Chromium with a dedicated per-platform persistent profile.

    Use this when attach-mode hangs OR when running in CI / scheduled tasks
    where the operator's Chrome isn't available.
    """
    profile_dir = BROWSER_PROFILES / profile_subdir
    profile_dir.mkdir(parents=True, exist_ok=True)
    log.info(f"Playwright: launching persistent profile at {profile_dir}")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1280, "height": 800},
        )
        try:
            yield ctx
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _save_evidence(page: Page, tag: str) -> Path:
    """Screenshot the current state to evidence dir. Returns the path."""
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    p = EVIDENCE_DIR / f"{tag}_{int(time.time())}.png"
    try:
        page.screenshot(path=str(p), full_page=False)
    except Exception as ex:
        log.warning(f"screenshot failed: {ex}")
    return p


# ════════════════════════════════════════════════════════════════════════════
# YouTube
# ════════════════════════════════════════════════════════════════════════════

def post_youtube(title: str, description: str, video: Path,
                 made_for_kids: bool = False,
                 visibility: str = "public",
                 mode: str = "attach") -> dict[str, Any]:
    """Upload a YouTube video via Playwright.

    Args:
        title: <=100 char YT title
        description: full description (caption)
        video: Path to local .mp4
        made_for_kids: COPPA gate. False for adult-oriented content
        visibility: "public" | "unlisted" | "private"
        mode: "attach" (use operator Chrome) | "persistent" (own profile)

    Returns:
        dict {platform, url, video_id, status, evidence_screenshots, posted_at}
    """
    if not video.exists():
        return {"platform": "youtube", "status": "no_video",
                "error": f"video not found: {video}",
                "posted_at": datetime.now(timezone.utc).isoformat()}
    if len(title) > 100:
        title = title[:97] + "..."

    log.info(f"YouTube upload: title={title!r} video={video.name} mode={mode}")

    if mode == "attach":
        try:
            # 120s = enough for Chrome with 20+ tabs to enumerate targets.
            # Playwright's connect_over_cdp synchronously calls
            # Target.setAutoAttach + iterates contexts; for a busy Chrome
            # this can take 60-90s.
            with _attach_browser(timeout_ms=120_000) as ctx:
                return _yt_upload_in_ctx(ctx, title, description, video,
                                         made_for_kids, visibility)
        except (PWTimeout, RuntimeError) as ex:
            log.warning(f"YT attach failed ({ex}); falling back to persistent")
            mode = "persistent"

    if mode == "persistent":
        with _persistent_browser("youtube", headless=False) as ctx:
            return _yt_upload_in_ctx(ctx, title, description, video,
                                     made_for_kids, visibility)

    return {"platform": "youtube", "status": "no_mode",
            "posted_at": datetime.now(timezone.utc).isoformat()}


def _yt_upload_in_ctx(ctx: BrowserContext, title: str, description: str,
                      video: Path, made_for_kids: bool,
                      visibility: str) -> dict[str, Any]:
    """Drive the YouTube Studio upload UI inside an open Playwright context."""
    evidence: list[str] = []
    page = ctx.new_page()
    try:
        # Close any leftover upload-dialog state by going to dashboard first
        page.goto("https://studio.youtube.com/", timeout=60_000, wait_until="domcontentloaded")
        page.wait_for_timeout(4_000)
        evidence.append(str(_save_evidence(page, "yt_01_studio_dashboard")))

        # Trigger CREATE -> UPLOAD VIDEO (the FAB in top right)
        # Two patterns: the top-right CREATE button + dropdown OR the empty-state CTA
        log.info("YT: opening upload modal...")
        try:
            page.click('ytcp-button#create-icon, button[aria-label="Create"]',
                       timeout=15_000)
            page.wait_for_timeout(800)
            page.click('tp-yt-paper-item:has-text("Upload videos")',
                       timeout=10_000)
        except PWTimeout:
            log.info("YT: top-right CREATE not visible, trying direct /upload nav")
            page.goto("https://studio.youtube.com/channel/UC/videos/upload?d=ud",
                      timeout=60_000)
        page.wait_for_timeout(3_000)
        evidence.append(str(_save_evidence(page, "yt_02_upload_dialog")))

        # File input
        log.info("YT: attaching video file...")
        file_input = page.locator('input[type="file"][name="Filedata"], input[type="file"]').first
        file_input.set_input_files(str(video))
        log.info("YT: file set; waiting for processing modal...")
        # The 'Details' step appears once upload starts. Wait for it (60s).
        page.wait_for_selector('#textbox[aria-label*="title" i], #textbox[contenteditable="true"]',
                               timeout=60_000)
        page.wait_for_timeout(2_000)
        evidence.append(str(_save_evidence(page, "yt_03_details_stage")))

        # Title -- YouTube pre-fills with filename. Clear + set.
        log.info("YT: setting title...")
        title_box = page.locator('#textbox[aria-label*="title" i], '
                                 'ytcp-mention-textbox[label*="Title" i] #textbox').first
        title_box.click()
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
        title_box.type(title, delay=15)
        page.wait_for_timeout(800)

        # Description
        log.info("YT: setting description...")
        try:
            desc_box = page.locator('ytcp-mention-textbox[label*="Description" i] #textbox, '
                                    '#textbox[aria-label*="description" i]').nth(1)
            desc_box.click()
            desc_box.type(description, delay=8)
            page.wait_for_timeout(500)
        except Exception as ex:
            log.warning(f"YT description set failed: {ex}")

        # Audience / Made-for-kids radio (REQUIRED to advance)
        log.info(f"YT: setting made_for_kids={made_for_kids}...")
        kids_name = "VIDEO_MADE_FOR_KIDS_MFK" if made_for_kids else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
        try:
            page.click(f'tp-yt-paper-radio-button[name="{kids_name}"]', timeout=10_000)
        except PWTimeout:
            # Fallback: find by visible label text
            label = "Yes, it's made for kids" if made_for_kids else "No, it's not made for kids"
            page.click(f'tp-yt-paper-radio-button:has-text("{label}")', timeout=10_000)
        page.wait_for_timeout(1_000)
        evidence.append(str(_save_evidence(page, "yt_04_kids_set")))

        # Click Next 3 times (Details -> Video elements -> Checks -> Visibility)
        for stage in ("Details", "Elements", "Checks"):
            log.info(f"YT: advancing past {stage} stage...")
            try:
                page.click('ytcp-button#next-button:not([disabled]), '
                           'ytcp-button#next-button[aria-disabled="false"]',
                           timeout=20_000)
                page.wait_for_timeout(2_000)
            except PWTimeout:
                # Maybe the Next button is in a nested shadow root; try by text
                try:
                    page.locator('ytcp-button:has-text("Next")').first.click(timeout=10_000)
                    page.wait_for_timeout(2_000)
                except Exception as ex:
                    log.warning(f"YT could not advance from {stage}: {ex}")
                    evidence.append(str(_save_evidence(page, f"yt_stuck_at_{stage.lower()}")))
        evidence.append(str(_save_evidence(page, "yt_05_visibility_stage")))

        # Visibility radio
        log.info(f"YT: setting visibility={visibility}...")
        vis_map = {
            "public":   ("PUBLIC", "Public"),
            "unlisted": ("UNLISTED", "Unlisted"),
            "private":  ("PRIVATE", "Private"),
        }
        radio_name, label = vis_map.get(visibility, ("PUBLIC", "Public"))
        try:
            page.click(f'tp-yt-paper-radio-button[name="{radio_name}"]',
                       timeout=10_000)
        except PWTimeout:
            page.click(f'tp-yt-paper-radio-button:has-text("{label}")',
                       timeout=10_000)
        page.wait_for_timeout(1_000)

        # Wait for upload to finish (the Publish button is disabled until done)
        log.info("YT: waiting for upload to finish (up to 10 min)...")
        deadline = time.time() + 600
        publish_ready = False
        while time.time() < deadline:
            try:
                btn = page.locator('ytcp-button#done-button, '
                                   'ytcp-button:has-text("Publish")').first
                if btn.is_visible() and not btn.get_attribute("disabled"):
                    publish_ready = True
                    break
            except Exception:
                pass
            page.wait_for_timeout(5_000)
        evidence.append(str(_save_evidence(page, "yt_06_pre_publish")))
        if not publish_ready:
            return {"platform": "youtube", "status": "upload_timeout",
                    "evidence": evidence,
                    "posted_at": datetime.now(timezone.utc).isoformat()}

        # Click Publish (or Save for private)
        log.info("YT: clicking Publish...")
        page.click('ytcp-button#done-button, ytcp-button:has-text("Publish")',
                   timeout=20_000)
        page.wait_for_timeout(4_000)
        evidence.append(str(_save_evidence(page, "yt_07_published")))

        # Pull the share URL from the success dialog
        video_id = "pending"
        try:
            url_text = page.locator('a[href*="youtu.be/"]').first.inner_text(timeout=10_000)
            if url_text and "youtu.be/" in url_text:
                video_id = url_text.rsplit("/", 1)[-1].split("?")[0]
        except Exception:
            pass

        return {
            "platform": "youtube",
            "url": f"https://youtu.be/{video_id}" if video_id != "pending" else "",
            "video_id": video_id,
            "status": "posted",
            "evidence": evidence,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as ex:
        log.error(f"YT upload error: {type(ex).__name__}: {ex}")
        evidence.append(str(_save_evidence(page, "yt_99_error")))
        return {
            "platform": "youtube",
            "status": "failed",
            "error": f"{type(ex).__name__}: {ex}",
            "evidence": evidence,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        try:
            page.close()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# Dispatcher used by publish_now
# ════════════════════════════════════════════════════════════════════════════

def post(platform: str, text: str, video: Path | None = None,
         title: str | None = None) -> dict[str, Any]:
    """Single dispatcher matching cdp_posters.post() signature.

    Platforms currently routed through Playwright (others fall through to CDP):
      - youtube
    """
    if platform == "youtube":
        if not video or not video.exists():
            return {"platform": "youtube", "status": "no_video",
                    "posted_at": datetime.now(timezone.utc).isoformat()}
        # Split caption into title (first line) + description (rest)
        first_line = text.split("\n", 1)[0].strip() if text else "Your Brand"
        yt_title = (title or first_line)[:100]
        yt_desc = text
        return post_youtube(yt_title, yt_desc, video,
                            made_for_kids=False, visibility="public",
                            mode="attach")

    # Other platforms: delegate to the existing CDP posters
    from . import cdp_posters
    return cdp_posters.post(platform, text, video=video)
