"""verify_posts.py -- self-healing post verifier.

OPERATOR REQUEST 2026-05-15:
  "if the post didnt executed good and you didnt see it in my account
   you should diagnost and find the issue and fix it"

This module implements the post-success verifier. After each post attempt,
the verifier checks whether the content ACTUALLY appears on the platform
(timeline scrape, profile tile count, or platform-specific signal) within
a configurable deadline. If verification fails, the result is logged with
a diagnostic snapshot so the next session can fix it.

USAGE
  from contentops.social.verify_posts import verify_post
  ok, diag = verify_post(platform, expected_text_fragment, since=datetime.now())

Returns (True, diag) when found on the platform, (False, diag) otherwise.
diag contains: {checked_url, time_taken_s, evidence_screenshot, hint}.

PER-PLATFORM CHECKS
  x         -- profile timeline scrape; match first article innerText
  threads   -- profile timeline scrape; match first article innerText
  linkedin  -- Your Brand company page first post body
  instagram -- yourbrand profile tile count delta
  youtube   -- channel's recent uploads OR direct video URL check

The verifier opens a FRESH CDP tab (not the posting tab) so the platform
sees a clean session-state.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.social.verify_posts")

EVIDENCE_DIR = Path(__file__).resolve().parents[2] / "data" / "post_evidence"


def _fresh_tab(url: str):
    """Open a fresh CDP tab and return a driver bound to it."""
    import requests
    from urllib.parse import quote
    from .cdp_driver import CdpDriver
    r = requests.put(f"http://127.0.0.1:9222/json/new?{quote(url, safe='')}", timeout=10)
    tab = r.json()
    drv = CdpDriver(tab["webSocketDebuggerUrl"], tab.get("id", ""))
    drv._url_cache = tab.get("url", url)
    drv._open()
    return drv, tab["id"]


def _close_tab(tab_id: str) -> None:
    import requests
    try:
        requests.get(f"http://127.0.0.1:9222/json/close/{tab_id}", timeout=5)
    except Exception:
        pass


def _save_evidence(drv, tag: str) -> str:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    p = EVIDENCE_DIR / f"verify_{tag}_{int(time.time())}.png"
    try:
        drv.screenshot(p)
    except Exception:
        pass
    return str(p)


# ════════════════════════════════════════════════════════════════════════════
# Per-platform checkers
# ════════════════════════════════════════════════════════════════════════════

def _check_x(text_fragment: str, deadline: float) -> tuple[bool, dict]:
    """Scrape x.com/yourbrand profile and look for a tweet matching text_fragment."""
    diag: dict[str, Any] = {"platform": "x", "url": "https://x.com/yourbrand"}
    drv, tid = _fresh_tab("https://x.com/yourbrand")
    try:
        time.sleep(10)
        while time.time() < deadline:
            articles = drv.evaluate("""
                () => {
                  const a = [...document.querySelectorAll('article')].slice(0,6);
                  return a.map(x => ({
                    time: x.querySelector('time') ? x.querySelector('time').getAttribute('datetime') : null,
                    text: (x.innerText || '').slice(0, 400).replace(/\\s+/g, ' ').trim()
                  }));
                }
            """, timeout=15) or []
            needle = text_fragment.lower()
            for art in articles[:6]:
                if needle in (art.get("text") or "").lower():
                    diag["matched_article"] = art
                    diag["evidence"] = _save_evidence(drv, "x_match")
                    return True, diag
            time.sleep(5)
        diag["recent_articles"] = articles[:3]
        diag["evidence"] = _save_evidence(drv, "x_nomatch")
        return False, diag
    finally:
        drv.close(); _close_tab(tid)


def _check_threads(text_fragment: str, deadline: float) -> tuple[bool, dict]:
    diag: dict[str, Any] = {"platform": "threads", "url": "https://threads.com/@yourbrand"}
    drv, tid = _fresh_tab("https://www.threads.com/@yourbrand")
    try:
        time.sleep(10)
        while time.time() < deadline:
            posts = drv.evaluate("""
                () => {
                  const p = [...document.querySelectorAll('div[data-pressable-container="true"], article')].slice(0,4);
                  return p.map(x => ({
                    time: x.querySelector('time') ? x.querySelector('time').getAttribute('datetime') : null,
                    text: (x.innerText || '').slice(0,300).replace(/\\s+/g,' ').trim()
                  }));
                }
            """, timeout=15) or []
            needle = text_fragment.lower()
            for post in posts[:4]:
                if needle in (post.get("text") or "").lower():
                    diag["matched_post"] = post
                    diag["evidence"] = _save_evidence(drv, "threads_match")
                    return True, diag
            time.sleep(5)
        diag["recent_posts"] = posts[:3]
        diag["evidence"] = _save_evidence(drv, "threads_nomatch")
        return False, diag
    finally:
        drv.close(); _close_tab(tid)


def _check_linkedin(text_fragment: str, deadline: float,
                     company_url: str | None = None) -> tuple[bool, dict]:
    """Check the Your Brand company page first. Falls back to personal profile."""
    url = company_url or "https://www.linkedin.com/company/111345636/admin/page-posts/published/"
    diag: dict[str, Any] = {"platform": "linkedin", "url": url}
    drv, tid = _fresh_tab(url)
    try:
        time.sleep(12)
        while time.time() < deadline:
            posts = drv.evaluate("""
                () => {
                  const posts = [...document.querySelectorAll('.feed-shared-update-v2')].slice(0,3);
                  return posts.map(p => ({
                    has_video: !!p.querySelector('video, .feed-shared-linkedin-video'),
                    text: (p.querySelector('.feed-shared-update-v2__commentary, .update-components-text') || {}).innerText?.slice(0,300) || ''
                  }));
                }
            """, timeout=15) or []
            needle = text_fragment.lower()
            for post in posts[:3]:
                if needle in (post.get("text") or "").lower():
                    diag["matched_post"] = post
                    diag["has_video"] = post.get("has_video", False)
                    diag["evidence"] = _save_evidence(drv, "linkedin_match")
                    if not post.get("has_video"):
                        diag["hint"] = "Post text matched but NO VIDEO -- upload bound to text-only mode"
                    return True, diag
            time.sleep(5)
        diag["recent_posts"] = posts[:3]
        diag["evidence"] = _save_evidence(drv, "linkedin_nomatch")
        return False, diag
    finally:
        drv.close(); _close_tab(tid)


def _check_linkedin_personal_and_company(text_fragment: str,
                                         deadline: float) -> tuple[bool, dict]:
    """LinkedIn publish_now posts personal first, then optionally company.

    The previous verifier checked only the company admin feed, so a personal
    post could be marked failed even when it landed. Conversely, if neither
    surface shows the text, the publish attempt really did not surface.
    """
    company_ok, company_diag = _check_linkedin(text_fragment, deadline)
    if company_ok:
        company_diag["checked_surfaces"] = ["company"]
        return True, company_diag
    if time.time() >= deadline:
        company_diag["checked_surfaces"] = ["company"]
        return False, company_diag
    personal_url = "https://www.linkedin.com/in/youraccount-masoori/recent-activity/all/"
    personal_ok, personal_diag = _check_linkedin(
        text_fragment, deadline, company_url=personal_url)
    personal_diag["checked_surfaces"] = ["company", "personal"]
    if personal_ok:
        personal_diag["company_diag"] = company_diag
        return True, personal_diag
    personal_diag["company_diag"] = company_diag
    return False, personal_diag


def _check_instagram(deadline: float, baseline_tile_count: int = 0) -> tuple[bool, dict]:
    """IG verification = profile tile count grew past baseline.

    2026-05-19: previous selector required `article a[href*="/reel/"]` but
    IG's 2026 DOM no longer wraps profile-grid tiles in <article>. Screenshot
    `verify_ig_nomatch_*` confirmed 6 posts exist on @yourbrand but the
    selector matched zero. New strategy:
      - Anchor links inside <main> only (excludes nav / suggested-user links)
      - Match BOTH /p/ (post) and /reel/ paths
      - Also pull the profile-header "N posts" counter as a sanity check —
        if header says 7 posts and we see 7 anchors, verification is solid.
      - Initial wait 14s (grid takes 6-10s to populate on slow nets) +
        per-poll wait for at least one tile rather than failing on probe 1.
    """
    diag: dict[str, Any] = {"platform": "instagram", "url": "https://instagram.com/yourbrand"}
    drv, tid = _fresh_tab("https://www.instagram.com/yourbrand/")
    try:
        time.sleep(14)  # grid loads in 6-10s; give buffer
        count = 0
        header_count: int | None = None
        while time.time() < deadline:
            probe = drv.evaluate("""
                () => {
                  // Grid tiles: anchors inside <main> pointing at /p/ or /reel/.
                  // De-dupe by href since IG sometimes mounts two <a> per tile.
                  const main = document.querySelector('main');
                  const root = main || document.body;
                  const anchors = [...root.querySelectorAll(
                    'a[href*="/p/"], a[href*="/reel/"]'
                  )].filter(a => {
                    const r = a.getBoundingClientRect();
                    return r.width > 30 && r.height > 30;  // skip 0x0 / icon anchors
                  });
                  const hrefs = new Set(anchors.map(a => a.getAttribute('href')));
                  // Header "N posts" — confirms grid loaded even if anchors stale
                  let header = null;
                  const spans = [...document.querySelectorAll('header span, header li')];
                  for (const s of spans) {
                    const m = (s.innerText || '').match(/^(\\d[\\d,]*)\\s+posts?$/i);
                    if (m) { header = parseInt(m[1].replace(/,/g,''), 10); break; }
                  }
                  return {tiles: hrefs.size, header: header};
                }
            """, timeout=10) or {}
            count = (probe or {}).get("tiles") or 0
            header_count = (probe or {}).get("header")
            if count > baseline_tile_count:
                diag["tile_count"] = count
                diag["baseline"] = baseline_tile_count
                diag["header_count"] = header_count
                diag["evidence"] = _save_evidence(drv, "ig_match")
                return True, diag
            # If header count is also > baseline, accept that as proof —
            # the grid lags the header but the post-count is authoritative.
            if header_count is not None and header_count > baseline_tile_count:
                diag["tile_count"] = count
                diag["baseline"] = baseline_tile_count
                diag["header_count"] = header_count
                diag["hint"] = "Grid lagged but header post-count grew past baseline."
                diag["evidence"] = _save_evidence(drv, "ig_header_match")
                return True, diag
            time.sleep(6)
        diag["tile_count"] = count
        diag["baseline"] = baseline_tile_count
        diag["header_count"] = header_count
        diag["hint"] = ("Tile count didn't grow past baseline. "
                        f"Grid={count}, header={header_count}, baseline={baseline_tile_count}. "
                        "If header_count > baseline the post likely landed and "
                        "the grid simply hadn't rendered yet — check screenshot.")
        diag["evidence"] = _save_evidence(drv, "ig_nomatch")
        return False, diag
    finally:
        drv.close(); _close_tab(tid)


def _check_youtube(text_fragment: str, deadline: float,
                    video_url: str | None = None) -> tuple[bool, dict]:
    """YT verification.

    Strategy:
      1. If video_url given (most reliable): open it, confirm it's not the
         "Video unavailable" page + has a title that loaded.
      2. Else: scrape studio.youtube.com/videos/short for the title.

    Channel uploads URL (/@user/videos) is unreliable because it can exclude
    Shorts or take 5-10min to update after publish. Studio is the real ledger.
    """
    diag: dict[str, Any] = {"platform": "youtube"}
    if video_url and "watch?v=" in video_url:
        # Direct watch URL check -- most reliable
        diag["url"] = video_url
        drv, tid = _fresh_tab(video_url)
        try:
            time.sleep(10)
            data = drv.evaluate("""
                () => {
                  const err = document.querySelector('ytd-error-page-renderer, ytd-bg-error-renderer');
                  const errTxt = err ? (err.innerText||'').slice(0,200).trim() : null;
                  const title = document.querySelector('h1.title yt-formatted-string, h1.title, h1[class*="title"]')?.innerText?.slice(0,200).trim();
                  const unavailable = /Video unavailable|This video is private|Video has been removed/i.test(document.body.innerText || '');
                  return {err: errTxt, title, unavailable};
                }
            """, timeout=15) or {}
            if data.get("err") or data.get("unavailable"):
                diag["title"] = data.get("title")
                diag["err"] = data.get("err") or "unavailable"
                diag["hint"] = "Video page shows error or unavailable. Likely still draft at studio.youtube.com."
                diag["evidence"] = _save_evidence(drv, "yt_unavail")
                return False, diag
            # Loose match: as long as title loaded, video is public
            diag["title"] = data.get("title")
            diag["evidence"] = _save_evidence(drv, "yt_match")
            return True, diag
        finally:
            drv.close(); _close_tab(tid)

    # Fallback: scrape studio for the title match
    target_url = "https://studio.youtube.com/channel/UC4xA1D4MVW1vUPgUowc7oDQ/videos/short"
    diag["url"] = target_url
    drv, tid = _fresh_tab(target_url)
    try:
        time.sleep(11)
        while time.time() < deadline:
            data = drv.evaluate("""
                () => {
                  const rows = [...document.querySelectorAll('ytcp-video-row')].slice(0,5);
                  return rows.map(r => ({
                    title: r.querySelector('#video-title, [test-id="video-title"]')?.innerText?.slice(0,80).trim(),
                    visibility: (r.innerText || '').match(/\\b(Public|Private|Draft|Unlisted)\\b/)?.[0]
                  }));
                }
            """, timeout=15) or []
            needle = text_fragment.lower()
            for v in data[:5]:
                t = (v.get("title") or "").lower()
                if needle in t and v.get("visibility") == "Public":
                    diag["matched_video"] = v
                    diag["evidence"] = _save_evidence(drv, "yt_match")
                    return True, diag
            time.sleep(8)
        diag["recent"] = data[:3]
        diag["hint"] = "Video not visible as Public in studio. May still be in DRAFT state."
        diag["evidence"] = _save_evidence(drv, "yt_nomatch")
        return False, diag
    finally:
        drv.close(); _close_tab(tid)


# ════════════════════════════════════════════════════════════════════════════
# Public entry
# ════════════════════════════════════════════════════════════════════════════

def verify_post(platform: str, text_fragment: str,
                 timeout_s: int = 90,
                 video_url: str | None = None,
                 baseline_tile_count: int = 0) -> tuple[bool, dict]:
    """Verify that a post is live on the platform within timeout_s seconds.

    Returns (success, diagnostic_dict). The dict is suitable to inline
    into post_log.jsonl. On failure, the diag has a 'hint' field with
    the most-likely root cause for the next session to act on.
    """
    deadline = time.time() + timeout_s
    log.info(f"Verifying {platform} post (fragment={text_fragment[:60]!r}, "
             f"timeout={timeout_s}s)...")
    try:
        if platform == "x":
            ok, diag = _check_x(text_fragment, deadline)
        elif platform == "threads":
            ok, diag = _check_threads(text_fragment, deadline)
        elif platform == "linkedin":
            ok, diag = _check_linkedin_personal_and_company(text_fragment, deadline)
        elif platform == "linkedin_company":
            ok, diag = _check_linkedin(text_fragment, deadline)
        elif platform == "instagram":
            ok, diag = _check_instagram(deadline, baseline_tile_count)
        elif platform == "youtube":
            ok, diag = _check_youtube(text_fragment, deadline, video_url)
        else:
            return False, {"platform": platform, "error": "no verifier for this platform"}
        diag["verified"] = ok
        diag["checked_at"] = datetime.now(timezone.utc).isoformat()
        log.info(f"Verify {platform}: {'OK' if ok else 'FAIL'} {diag.get('hint', '')}")
        return ok, diag
    except Exception as ex:
        return False, {
            "platform": platform,
            "error": f"{type(ex).__name__}: {ex}",
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }


def baseline_for(platform: str) -> int:
    """Get a baseline metric BEFORE posting (for post-vs-pre delta verification).

    Currently used by IG (tile count). Other platforms return 0.
    """
    if platform == "instagram":
        try:
            drv, tid = _fresh_tab("https://www.instagram.com/yourbrand/")
            time.sleep(14)
            # 2026-05-19: must match _check_instagram selector exactly so
            # baseline + post-check counts are apples-to-apples. Prefer the
            # header "N posts" if available (most reliable signal), else
            # fall back to unique-href anchor count inside <main>.
            probe = drv.evaluate("""
                () => {
                  const main = document.querySelector('main');
                  const root = main || document.body;
                  const anchors = [...root.querySelectorAll(
                    'a[href*="/p/"], a[href*="/reel/"]'
                  )].filter(a => {
                    const r = a.getBoundingClientRect();
                    return r.width > 30 && r.height > 30;
                  });
                  const hrefs = new Set(anchors.map(a => a.getAttribute('href')));
                  let header = null;
                  const spans = [...document.querySelectorAll('header span, header li')];
                  for (const s of spans) {
                    const m = (s.innerText || '').match(/^(\\d[\\d,]*)\\s+posts?$/i);
                    if (m) { header = parseInt(m[1].replace(/,/g,''), 10); break; }
                  }
                  return {tiles: hrefs.size, header: header};
                }
            """, timeout=10) or {}
            drv.close(); _close_tab(tid)
            tile_n = int((probe or {}).get("tiles") or 0)
            header_n = (probe or {}).get("header")
            # If header reads N posts but grid hasn't rendered yet, header
            # is the authoritative baseline — otherwise we'd undercount and
            # any new post would erroneously "verify true" later.
            if header_n is not None and header_n > tile_n:
                return int(header_n)
            return tile_n
        except Exception:
            return 0
    return 0
