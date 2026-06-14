"""Background scheduler — the daemon that drives periodic scrapes and viral-queue handoff.

Runs APScheduler's BackgroundScheduler inside the FastAPI dashboard process (via
lifespan hook). Each niche in niches.yaml has a `scrape_interval_minutes`; the
scheduler creates one APScheduler job per niche, with crash-free execution.

Lifecycle:
  dashboard startup  → init_scheduler()     # reads niches.yaml, starts jobs
  niche config change → reload_scheduler()  # cancel + recreate jobs for that niche
  dashboard shutdown → shutdown_scheduler()

What each scheduled job does:
  1. Scrape all sources in this niche (bounded — plugin errors are swallowed)
  2. Keyword-filter + db.insert_items for dedup
  3. Score virality for fresh items via contentops.viral
  4. If score >= viral_threshold: write data/viral_queue/<item_id>.json so the
     news-to-video pipeline can pick it up (via Claude Code watching the dir OR
     a second APScheduler job that renders from the queue)

Why in-process vs separate daemon:
  - Single node, single machine (RTX 4060 laptop) — no distributed needs
  - Dashboard is already a long-running process; piggybacking it saves an exe
  - APScheduler job store can be SQLAlchemy (survives restart), but for now
    memory-backed is fine — config is source of truth, jobs rebuild on boot
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import db, feedback, scraper, viral
from .scrapers import SCRAPER_REGISTRY, get_scraper

log = logging.getLogger("contentops.scheduler")
# Suppress APScheduler's own INFO chatter — it logs "Added job", "Scheduler started"
# etc. on every scrape cycle. We emit our own structured telemetry via _last_runs.
logging.getLogger("apscheduler").setLevel(logging.WARNING)

VIRAL_QUEUE_DIR = Path(__file__).resolve().parents[1] / "data" / "viral_queue"
VIRAL_QUEUE_DIR.mkdir(parents=True, exist_ok=True)

_scheduler: BackgroundScheduler | None = None

# Last-run telemetry, for the dashboard status pane
_last_runs: dict[str, dict[str, Any]] = {}


def _run_one_niche(niche_name: str) -> None:
    """Do a full scrape-score-enqueue pass for one niche. Crash-free by design."""
    t0 = time.time()
    result: dict[str, Any] = {
        "niche": niche_name,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "items_fetched": 0,
        "items_inserted": 0,
        "viral_queued": 0,
        "errors": [],
    }
    try:
        cfg = scraper.load_niches()
        if niche_name not in cfg:
            result["errors"].append(f"unknown niche: {niche_name}")
            _last_runs[niche_name] = result
            return
        nc = cfg[niche_name]
        keywords = nc.get("keywords", [])
        threshold = int(nc.get("viral_threshold", 70))

        # ── 1. Scrape via plugin registry ──────────────────────────────────
        fetched: list[dict[str, Any]] = []
        for src in nc.get("sources", []):
            stype = src.get("type")
            plugin = get_scraper(stype)
            if plugin is None:
                result["errors"].append(f"no scraper plugin for type '{stype}'")
                continue
            try:
                items = plugin.fetch(src, since=None)   # TODO: pass last-run ts
            except Exception as ex:
                result["errors"].append(f"{stype} crashed: {ex}")
                continue
            # Normalize ScrapedItem → legacy dict shape for db.insert_items
            for it in items:
                fetched.append({
                    "source":       it.source,
                    "title":        it.title,
                    "url":          it.url,
                    "summary":      it.summary,
                    "published_at": it.published_at,
                    # Store extras as a sidecar JSON blob on the item for later
                    "extras_json":  json.dumps(it.extras, ensure_ascii=False),
                    "evidence_image_url": it.evidence_image_url,
                })
        result["items_fetched"] = len(fetched)

        # ── 2. Keyword filter ──────────────────────────────────────────────
        def matches(i: dict) -> bool:
            blob = f"{i.get('title','')} {i.get('summary','')}".lower()
            return any(k.lower() in blob for k in keywords)
        filtered = [i for i in fetched if matches(i)]
        inserted = db.insert_items(niche_name, filtered)
        result["items_inserted"] = inserted

        # ── 3. Score + viral-queue handoff ─────────────────────────────────
        try:
            viral.score_items(niche_name)   # existing scorer
        except Exception as ex:
            result["errors"].append(f"viral scoring: {ex}")
        try:
            top = db.top_items(niche_name, limit=20, min_score=float(threshold))
        except Exception as ex:
            result["errors"].append(f"top_items: {ex}")
            top = []
        for row in top:
            if row.get("status") not in ("scored",):
                continue  # only fresh scored items; skip already-scripted
            item_id = row["id"]
            qpath = VIRAL_QUEUE_DIR / f"{niche_name}_{item_id}.json"
            if qpath.exists():
                continue
            qpath.write_text(json.dumps({
                "niche": niche_name,
                "item_id": item_id,
                "score": row.get("score"),
                "title": row.get("title"),
                "url":   row.get("url"),
                "source": row.get("source"),
                "summary": row.get("summary"),
                "queued_at": datetime.now(timezone.utc).isoformat(),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            result["viral_queued"] += 1

    except Exception as ex:
        result["errors"].append(f"unhandled: {ex}")
    finally:
        result["duration_s"] = round(time.time() - t0, 2)
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        _last_runs[niche_name] = result
        log.info(f"niche '{niche_name}' done in {result['duration_s']}s: "
                 f"fetched={result['items_fetched']} inserted={result['items_inserted']} "
                 f"viral={result['viral_queued']} errors={len(result['errors'])}")


# --- Refresh-before-pick (rule: "best pick always follows a fresh scrape") ---
# The agentic picker (contentops.agentic.observe.observe_state) reads
# data/viral_queue/*.json AS-IS from disk and never triggers a scrape, so it can
# pick the "best" item out of a STALE queue. refresh_all_niches() scrapes every
# active niche (reusing _run_one_niche) so the queue is fresh BEFORE the pick.
# It is freshness-guarded (skips if the queue was refreshed within max_age) so
# calling it on every OODA cycle doesn't hammer sources, and crash-free per
# niche (one bad source never aborts the rest). Scrape-only — it NEVER posts.
# Safe to call cross-process (no BackgroundScheduler required).

_REFRESH_MARKER = VIRAL_QUEUE_DIR / ".last_refresh"


def _last_refresh_iso() -> str | None:
    """ISO timestamp of the last full refresh, or None. Never raises."""
    try:
        if _REFRESH_MARKER.exists():
            return _REFRESH_MARKER.read_text(encoding="utf-8").strip() or None
    except OSError:
        pass
    return None


def _queue_fresh_within(max_age_minutes: float) -> bool:
    """True if the viral queue was refreshed within the window.

    Uses the newer of (a) the .last_refresh marker and (b) the newest queue
    file mtime — so a scrape driven by the in-process dashboard scheduler counts
    too, not just our own marker. Cross-process correct.
    """
    if max_age_minutes <= 0:
        return False
    newest = 0.0
    try:
        if _REFRESH_MARKER.exists():
            newest = _REFRESH_MARKER.stat().st_mtime
    except OSError:
        pass
    try:
        for p in VIRAL_QUEUE_DIR.glob("*.json"):
            m = p.stat().st_mtime
            if m > newest:
                newest = m
    except OSError:
        pass
    if newest <= 0:
        return False
    return (time.time() - newest) / 60.0 < max_age_minutes


def refresh_all_niches(max_age_minutes: float = 30.0,
                       force: bool = False) -> dict[str, Any]:
    """Scrape every active niche so the viral queue is fresh before a pick.

    max_age_minutes: skip if the queue is already fresher than this (freshness
                     guard). Overridable via CONTENTOPS_REFRESH_MAX_AGE_MIN.
    force:           bypass the freshness guard and always scrape.

    Returns {refreshed, skipped, niches, errors, ...}. Never raises. Scrape-only.
    """
    env_max = os.environ.get("CONTENTOPS_REFRESH_MAX_AGE_MIN")
    if env_max:
        try:
            max_age_minutes = float(env_max)
        except ValueError:
            pass

    if not force and _queue_fresh_within(max_age_minutes):
        return {"refreshed": False, "skipped": True,
                "reason": f"queue fresh (< {max_age_minutes:.0f}m old)",
                "niches": [], "errors": []}

    out: dict[str, Any] = {"refreshed": True, "skipped": False,
                           "niches": [], "errors": []}
    try:
        cfg = scraper.load_niches()
    except Exception as ex:
        out["refreshed"] = False
        out["errors"].append(f"load_niches failed: {type(ex).__name__}: {ex}")
        return out

    for niche_name, nc in cfg.items():
        if int(nc.get("scrape_interval_minutes", 60)) <= 0:
            continue  # paused niche — respect the operator's pause
        try:
            _run_one_niche(niche_name)
            out["niches"].append(niche_name)
        except Exception as ex:  # crash-free: one bad niche never aborts the rest
            out["errors"].append(f"{niche_name}: {type(ex).__name__}: {ex}")

    # Touch the marker even when a scrape adds no new items, so the freshness
    # clock advances (an empty scrape wouldn't bump any *.json mtime otherwise).
    try:
        _REFRESH_MARKER.write_text(datetime.now(timezone.utc).isoformat(),
                                   encoding="utf-8")
    except OSError:
        pass

    log.info(f"refresh_all_niches: scraped {len(out['niches'])} niche(s), "
             f"{len(out['errors'])} error(s); viral_queue="
             f"{len(list(VIRAL_QUEUE_DIR.glob('*.json')))}")
    return out


def _run_feedback_scan() -> None:
    """Weekly: detect rejection patterns and file improvement tickets.

    Per CLAUDE.md "Rejections without feedback = wasted signal" — this turns
    operator rejection comments into auto-filed P2 tickets in the inbox.
    Crash-free by design (logs and continues even if scan fails).
    """
    try:
        tickets = feedback.scan_for_patterns(window_days=14, min_count=3)
        if tickets:
            path = feedback.write_tickets(tickets)
            log.info(f"feedback scan: {len(tickets)} pattern(s) → {path}")
        else:
            log.info("feedback scan: no recurring patterns this window")
    except Exception as ex:
        log.warning(f"feedback scan crashed: {ex}")


def _run_motion_diagram_daily() -> None:
    """Daily: render 1 news + 1 education + 1 security motion-diagram explainer.

    Picks top item per lane from data/viral_queue/, classifies via
    motion_diagram_router, renders via motion_diagram_pipeline, stages in
    data/motion_diagram_approval_queue/ for orange-approve review.
    Crash-free; logs failures to motion_diagram_daily_log.jsonl.
    """
    try:
        from .app_state import should_run
        ok, reason = should_run()
        if not ok:
            log.info(f"motion-diagram daily-mix: skipped (generation gate) — {reason}")
            return
        # Refresh the queue first so the education/security lanes pick FRESH
        # items (the news lane already prepends live RSS inside run_daily_mix).
        try:
            refresh_all_niches()
        except Exception as ex:
            log.warning(f"motion-diagram daily-mix: pre-refresh skipped ({ex})")
        from .motion_diagram_daily import run_daily_mix
        summary = run_daily_mix(dry_run=False, max_per_lane=1)
        log.info(
            f"motion-diagram daily-mix: rendered={len(summary['renders'])} "
            f"errors={len(summary['errors'])} elapsed={summary['elapsed_s']}s"
        )
    except Exception as ex:
        log.warning(f"motion-diagram daily-mix crashed: {ex}")


def _install_jobs(sched: BackgroundScheduler) -> None:
    """Read niches.yaml and create/update one job per niche, plus housekeeping jobs."""
    cfg = scraper.load_niches()
    # Remove jobs that no longer have a niche
    active_ids = {f"niche:{n}" for n in cfg}
    for job in list(sched.get_jobs()):
        if job.id.startswith("niche:") and job.id not in active_ids:
            sched.remove_job(job.id)
    # Add/update jobs for current niches
    for niche_name, nc in cfg.items():
        interval_min = int(nc.get("scrape_interval_minutes", 60))
        if interval_min <= 0:
            continue  # niche is paused
        job_id = f"niche:{niche_name}"
        trig = IntervalTrigger(minutes=interval_min)
        if sched.get_job(job_id):
            sched.reschedule_job(job_id, trigger=trig)
        else:
            sched.add_job(
                _run_one_niche, trigger=trig, id=job_id, args=[niche_name],
                coalesce=True, max_instances=1,
                next_run_time=datetime.now(timezone.utc) + timedelta(
                    minutes=int(os.environ.get("SCRAPE_STARTUP_DELAY_MINUTES", "5"))
                ),  # delay first run (override via SCRAPE_STARTUP_DELAY_MINUTES env)
            )

    # Weekly feedback-pattern scan — Sundays 06:00 UTC.
    # CLAUDE.md "approval-feedback-loop" rule: every reject comment feeds the
    # next-iteration improvement loop. This job runs scan_for_patterns() and
    # writes tickets to inbox.md when 3+ rejections share a category in 14d.
    if not sched.get_job("feedback:weekly-scan"):
        sched.add_job(
            _run_feedback_scan,
            trigger=CronTrigger(day_of_week="sun", hour=6, minute=0, timezone="UTC"),
            id="feedback:weekly-scan",
            coalesce=True,
            max_instances=1,
        )

    # Daily motion-diagram mix — 06:00 America/Toronto (= 10:00 or 11:00 UTC
    # depending on DST). Picks top viral-queue item per lane and renders 3
    # motion-diagram videos for the operator's morning review.
    # Operator can override with env CONTENTOPS_MD_DAILY_HOUR (24h, ET).
    md_hour_et = int(os.environ.get("CONTENTOPS_MD_DAILY_HOUR", "6"))
    if not sched.get_job("motion_diagram:daily-mix"):
        sched.add_job(
            _run_motion_diagram_daily,
            trigger=CronTrigger(hour=md_hour_et, minute=0,
                                 timezone="America/Toronto"),
            id="motion_diagram:daily-mix",
            coalesce=True,
            max_instances=1,
        )


def init_scheduler() -> BackgroundScheduler:
    """Start the scheduler. Idempotent — safe to call multiple times."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler
    _scheduler = BackgroundScheduler(timezone="UTC", daemon=True)
    _install_jobs(_scheduler)
    _scheduler.start()
    log.info(f"scheduler started with {len(_scheduler.get_jobs())} jobs; "
             f"available plugins: {sorted(SCRAPER_REGISTRY.keys())}")
    return _scheduler


def reload_scheduler() -> None:
    """Re-read niches.yaml and reconcile scheduled jobs. Call after a niche edit."""
    if _scheduler is None:
        return
    _install_jobs(_scheduler)


def get_scheduler():
    """Return the active BackgroundScheduler instance (or None if not started)."""
    return _scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is None or not _scheduler.running:
        return
    _scheduler.shutdown(wait=False)
    _scheduler = None


def status() -> dict[str, Any]:
    """Dashboard-friendly snapshot of scheduler state + last-run per niche."""
    sched = _scheduler
    return {
        "running": bool(sched and sched.running),
        "jobs": [
            {
                "id": j.id,
                "next_run_time": j.next_run_time.isoformat() if j.next_run_time else None,
                "trigger": str(j.trigger),
            }
            for j in (sched.get_jobs() if sched else [])
        ],
        "last_runs": _last_runs,
        "viral_queue_size": len(list(VIRAL_QUEUE_DIR.glob("*.json"))),
        "last_refresh": _last_refresh_iso(),
        "available_plugins": sorted(SCRAPER_REGISTRY.keys()),
    }


def trigger_now(niche_name: str) -> dict[str, Any]:
    """Manual run from dashboard — doesn't wait for the next interval."""
    _run_one_niche(niche_name)
    return _last_runs.get(niche_name, {"niche": niche_name, "errors": ["no result"]})
