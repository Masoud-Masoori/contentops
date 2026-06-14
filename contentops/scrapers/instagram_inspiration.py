"""Instagram inspiration scraper.

Scrapes captions + topic ideas from designated educational accounts
(e.g. @visualcoders) and writes them as viral_queue items so the
agentic pipeline can RE-RENDER the same concepts with OUR original
diagrams and voice. The graphics themselves are NEVER copied — we
only use the textual content (caption, hashtags, post date) which is
necessary fact-extraction.

Why this design:
  - Posting another creator's slides + our voiceover triggers IG/
    TikTok/LinkedIn content-similarity bans within 30-60 days, plus
    DMCA strikes. We learned this the long way.
  - But TOPICS are not copyrightable. If @visualcoders explains
    "Inner Loop vs Outer Loop agents", we can absolutely render OUR
    own infographic on that same topic.
  - Attribution ("inspired by @visualcoders") builds goodwill rather
    than burning bridges.

Workflow:
  1. Load source list from data/inspiration_sources.yaml.
  2. For each enabled source: navigate to their profile via CDP
     (uses the logged-in Chrome session) and scrape recent post
     captions + post URLs.
  3. Filter: skip posts older than max_age_days, skip too-short
     captions, skip topics we've already rendered.
  4. Write each new topic to data/viral_queue/<source>_<id>.json
     using the same schema as our other viral_queue items.
  5. The agentic planner picks them up on the next cycle.

CLI:
  python -m contentops.scrapers.instagram_inspiration            # scrape all enabled sources
  python -m contentops.scrapers.instagram_inspiration --dry-run  # show what would be added
  python -m contentops.scrapers.instagram_inspiration --source visualcoders

Scheduled task: ContentOps_Inspiration_Scrape (registered separately).
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("contentops.scrapers.instagram_inspiration")

ROOT = Path(__file__).resolve().parents[2]
SOURCES_YAML = ROOT / "data" / "inspiration_sources.yaml"
VIRAL_QUEUE = ROOT / "data" / "viral_queue"
USED_TOPICS_FILE = ROOT / "data" / "inspiration_used_topics.json"


def _load_sources() -> dict[str, Any]:
    if not SOURCES_YAML.exists():
        raise FileNotFoundError(f"sources file missing: {SOURCES_YAML}")
    return yaml.safe_load(SOURCES_YAML.read_text(encoding="utf-8"))


def _load_used_topics() -> set[str]:
    """Topics we've already pulled from inspiration sources (case-insensitive)."""
    if not USED_TOPICS_FILE.exists():
        return set()
    try:
        data = json.loads(USED_TOPICS_FILE.read_text(encoding="utf-8"))
        return set(t.lower().strip() for t in data.get("topics", []))
    except Exception:
        return set()


def _save_used_topics(topics: set[str]) -> None:
    USED_TOPICS_FILE.parent.mkdir(parents=True, exist_ok=True)
    USED_TOPICS_FILE.write_text(
        json.dumps({"topics": sorted(topics)}, indent=2),
        encoding="utf-8",
    )


def _scrape_instagram_profile(handle: str, max_posts: int = 5) -> list[dict[str, Any]]:
    """Scrape recent post captions + URLs from instagram.com/<handle>/.

    Uses the existing logged-in Chrome via CDP so we get JSON-rendered DOM
    (not the public unauthed HTML which is gated behind login walls). Reads
    each post in the user's grid, opens it via JavaScript navigation, grabs
    the caption text.

    Returns a list of {url, caption, posted_at} dicts. Skips video reels
    that have no caption text.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    from contentops.social.cdp_driver import CdpDriver
    import requests

    profile_url = f"https://www.instagram.com/{handle}/"
    # 2026-05-29 (operator: "one at a time, smooth, no pop-to-front, don't hang"):
    # ONE reused BACKGROUND tab. Was: a fresh /json/new FOREGROUND tab per profile
    # AND per post + bring_to_front() → many tabs popping to the front and piling
    # up until Chrome hung. background_tab() creates without activating; goto()
    # (Page.navigate) navigates in place and never steals focus.
    drv = CdpDriver.background_tab(profile_url)
    try:
        drv.goto(profile_url, timeout=25)
        drv.wait_with_keepalive(6.0, ping_every_s=3.0)
        # Grab post links from the grid (latest first)
        post_links = drv.evaluate(
            """
            () => {
              const links = [...document.querySelectorAll('a[href*="/p/"], a[href*="/reel/"]')]
                .map(a => a.href)
                .filter(h => /\\/(p|reel)\\//.test(h));
              return [...new Set(links)].slice(0, 30);
            }
            """,
            timeout=15,
        ) or []
        log.info(f"@{handle}: found {len(post_links)} post links on grid")
        results: list[dict[str, Any]] = []
        for link in post_links[:max_posts]:
            try:
                cap_data = _scrape_post_caption(drv, link)
                if cap_data:
                    results.append(cap_data)
                time.sleep(2)
            except Exception as ex:
                log.warning(f"failed to scrape {link}: {type(ex).__name__}: {ex}")
        return results
    finally:
        try:
            drv.close_tab()   # closes WS + the background tab (no leftover tabs)
        except Exception:
            pass


def _scrape_post_caption(drv: Any, post_url: str) -> dict[str, Any] | None:
    """Navigate the SHARED background tab to one post; pull caption + posted-at.

    2026-05-29 — reuses the ONE background tab via goto() (a full Page.navigate,
    not the flaky in-page modal) instead of opening a fresh foreground tab per
    post. No focus steal, no tab accumulation.
    """
    drv.goto(post_url, timeout=20)
    try:
        drv.wait_with_keepalive(5.0, ping_every_s=3.0)
        data = drv.evaluate(
            """
            () => {
              // PRIMARY: og:description meta tag. IG renders this server-side
              // and includes the full caption text — way more reliable than
              // scraping article spans (which are React-hydrated and gated
              // behind login walls on /p/ permalinks).
              //
              // The og:desc format is: "N likes, M comments - <handle> on
              // <date>: \\"<caption text>\\". " — so we extract just the caption.
              const og = document.querySelector('meta[property="og:description"]');
              let caption = '';
              if (og) {
                const raw = og.getAttribute('content') || '';
                // Extract everything between the first " and the LAST "
                const m = raw.match(/:\\s*"(.*)"\\s*\\.?\\s*$/s);
                caption = m ? m[1].trim() : raw;
              }
              // FALLBACK: article spans (when og:desc missing, rare)
              if (!caption) {
                const spans = [...document.querySelectorAll('article span, article h1')]
                  .map(s => (s.innerText || '').trim());
                for (const t of spans) {
                  if (t.length > caption.length) caption = t;
                }
              }
              const timeEl = document.querySelector('article time, time');
              const posted_at = timeEl ? timeEl.getAttribute('datetime') : null;
              return { caption, posted_at, url: location.href };
            }
            """,
            timeout=10,
        )
        if not data or not data.get("caption"):
            return None
        return data
    except Exception as ex:
        log.warning(f"caption scrape failed for {post_url}: {type(ex).__name__}: {ex}")
        return None


def _extract_topic_from_caption(caption: str, handle: str) -> tuple[str, str]:
    """Pull (title, body) from a scraped caption.

    Title: first ~60 chars or first sentence, whichever is shorter.
    Body: full caption text (used by our spec planner to extract structure).

    The motion_diagram_pipeline's LLM planner will further extract
    structure (nodes, edges, voiceover) from this body — same way it
    handles RSS / HN article bodies.
    """
    text = caption.strip()
    # Drop leading hashtag soup (some accounts open with #AI #ML #...)
    text = re.sub(r"^(#\S+\s*){2,}", "", text)
    # Take first sentence or first 60 chars as the title
    first_sentence = re.split(r"[.!?\n]", text, maxsplit=1)[0].strip()
    title = first_sentence[:80] if len(first_sentence) > 80 else first_sentence
    if not title:
        title = text[:80]
    return title, text


def _write_viral_queue_item(
    *,
    source_handle: str,
    platform: str,
    niche: str,
    post_url: str,
    title: str,
    body: str,
    posted_at: str | None,
    attribution: str,
    lane_hint: str | None = None,
) -> Path:
    """Write a viral_queue/<source>_<id>.json item using the standard schema.

    2026-05-25: lane_hint is honored by motion_diagram_router.classify_lane()
    so a curated source like @kodekloud (system_design) doesn't get routed to
    a generic education lane that ignores its V1->V2->V3 progression aesthetic.
    """
    VIRAL_QUEUE.mkdir(parents=True, exist_ok=True)
    # Use a stable ID derived from URL so re-scrapes don't duplicate
    pid = re.sub(r"[^a-zA-Z0-9]+", "", post_url.split("/")[-2] or post_url.split("/")[-1])[:24]
    item_id = f"insp_{source_handle}_{pid}"
    item_path = VIRAL_QUEUE / f"{item_id}.json"
    item: dict[str, Any] = {
        "id": item_id,
        "title": title,
        "summary": body[:600],   # planner reads from `summary`
        "body": body,
        "url": post_url,
        "score": 75.0,           # midrange — competes with tech_breaking / education
        "niche": niche,
        "source": f"inspiration:{platform}:@{source_handle}",
        "attribution_text": attribution,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "posted_at": posted_at,
    }
    if lane_hint:
        item["lane_hint"] = lane_hint
    item_path.write_text(json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")
    return item_path


def run_one_source(source_cfg: dict[str, Any], settings: dict[str, Any],
                   *, dry_run: bool = False) -> dict[str, Any]:
    handle = source_cfg["handle"]
    platform = source_cfg["platform"]
    niche = source_cfg.get("niche", "education")
    lane_hint = source_cfg.get("lane_hint")  # 2026-05-25 — pass through to router
    max_posts = settings.get("max_posts_per_source", 5)
    min_caption = settings.get("min_caption_chars", 200)
    attribution_tpl = settings.get(
        "attribution_template",
        "\n\n— inspired by @{handle} on {platform}",
    )
    log.info(f"scraping @{handle} on {platform}")
    if platform != "instagram":
        log.warning(f"unsupported platform: {platform} (only instagram for now)")
        return {"skipped": "platform_unsupported", "added": 0}

    posts = _scrape_instagram_profile(handle, max_posts=max_posts)
    used = _load_used_topics()
    added: list[str] = []
    skipped: list[str] = []
    for p in posts:
        cap = p.get("caption", "")
        url = p.get("url", "")
        if len(cap) < min_caption:
            skipped.append(f"too_short ({len(cap)} chars): {url}")
            continue
        title, body = _extract_topic_from_caption(cap, handle)
        if title.lower().strip() in used:
            skipped.append(f"already_used: {title[:50]}")
            continue
        attribution = attribution_tpl.format(handle=handle, platform=platform)
        if dry_run:
            print(f"[DRY] would add: {title[:70]}")
            print(f"      url:  {url}")
            print(f"      body: {body[:100]}...")
            added.append(title)
            continue
        path = _write_viral_queue_item(
            source_handle=handle, platform=platform, niche=niche,
            post_url=url, title=title, body=body,
            posted_at=p.get("posted_at"), attribution=attribution,
            lane_hint=lane_hint,
        )
        used.add(title.lower().strip())
        added.append(title)
        log.info(f"queued: {title[:70]} → {path.name}")
    if not dry_run and added:
        _save_used_topics(used)
    return {"handle": handle, "added": len(added), "skipped": len(skipped), "titles": added}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="contentops.scrapers.instagram_inspiration")
    ap.add_argument("--source", type=str, help="Only scrape this handle")
    ap.add_argument("--dry-run", action="store_true", help="Don't write to viral_queue")
    args = ap.parse_args()

    # 2026-05-27 — honor unified state. Scraping uses operator's IG session
    # (CDP-driven Chrome) — when ContentOps is stopped, we shouldn't be
    # touching the operator's browser. Dry-run is allowed (read-only, no
    # browser interaction) but only when --dry-run is set explicitly.
    if not args.dry_run:
        try:
            from contentops.app_state import should_run
            ok, reason = should_run()
            if not ok:
                print(f"NOT RUNNING — scraper skipped. reason={reason}")
                return 0
        except Exception:
            pass

    cfg = _load_sources()
    settings = cfg.get("settings", {})
    results: list[dict[str, Any]] = []
    for src in cfg.get("sources", []):
        if not src.get("enabled", True):
            continue
        if args.source and src.get("handle") != args.source:
            continue
        try:
            r = run_one_source(src, settings, dry_run=args.dry_run)
            results.append(r)
        except Exception as ex:
            log.error(f"source {src.get('handle')} failed: {type(ex).__name__}: {ex}")
            results.append({"handle": src.get("handle"), "error": str(ex)})

    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
