"""Auto-cleanup for the ContentOps render queue.

Strategy: a render dir lives in data/motion_diagram_approval_queue/<id>/.
After its videos get posted to social, we don't need the files locally any
more (each render is ~10MB after cover-bake, the queue accumulates fast).

This script scans the queue, looks up the latest "posted_at" timestamp for
each render_id in data/post_log.jsonl, and deletes dirs whose last post is
older than TTL_DAYS (default: 2 days). Idempotent — safe to run repeatedly.

Posts that NEVER landed (status: failed throughout) are also cleaned up
after MAX_AGE_DAYS so abandoned renders don't accumulate forever.

Run modes:
  python -m contentops.cleanup                 # dry-run: list what would be deleted
  python -m contentops.cleanup --apply         # actually delete
  python -m contentops.cleanup --ttl-days 1    # tighter TTL

Schedule via Windows Task Scheduler to fire once per day (registered as
"ContentOps_Queue_Cleanup").
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path

log = logging.getLogger("contentops.cleanup")

ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIR = ROOT / "data" / "motion_diagram_approval_queue"
POST_LOG = ROOT / "data" / "post_log.jsonl"

# Default TTL: 1 day after last successful post (operator: "after 24h").
# Combined with is_render_done() — render is reaped only after BOTH
# 24h elapsed AND it hit the target platforms.
DEFAULT_TTL_DAYS = 1
# Maximum age for renders that NEVER successfully posted (orphaned renders).
# Slightly longer to give failed posts a chance to retry before reaping.
DEFAULT_MAX_AGE_DAYS = 2


CLEANED_LOG = ROOT / "data" / "cleaned_renders.jsonl"


def _write_tombstone(render_id: str, log_rows: list[dict]) -> None:
    """Append a dedup tombstone: records that this render was posted + reaped.
    The publisher/planner can consult this to guarantee no re-post/re-render even
    after the local files are gone. Append-only; never deleted by cleanup."""
    try:
        hit = sorted(_platforms_hit_for_render(render_id, log_rows))
        last = _last_post_for_render(render_id, log_rows)
        rec = {
            "render_id": render_id,
            "platforms_posted": hit,
            "last_post_at": last.isoformat() if last else None,
            "cleaned_at": datetime.now(timezone.utc).isoformat(),
        }
        CLEANED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with CLEANED_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as ex:
        log.warning(f"tombstone write failed for {render_id}: {ex}")


def already_cleaned(render_id: str) -> bool:
    """True if this render was posted + reaped (in cleaned_renders.jsonl).
    Lets dedup logic block re-posting a render whose files are gone."""
    if not CLEANED_LOG.exists():
        return False
    try:
        for line in CLEANED_LOG.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(line).get("render_id") == render_id:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _read_post_log() -> list[dict]:
    if not POST_LOG.exists():
        return []
    rows = []
    for line in POST_LOG.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _last_post_for_render(render_id: str, log_rows: list[dict]) -> datetime | None:
    """Latest successful posted_at timestamp for this render_id, across all
    platforms. Returns None if no entry ever marked posted/unknown/verify_failed.

    "verify_failed" counts as "posted" here because the post almost always
    landed; verifier just couldn't see it within 90s.
    """
    latest: datetime | None = None
    for r in log_rows:
        if r.get("status") not in ("posted", "unknown", "verify_failed", "posted_text_only"):
            continue
        rd = r.get("render_dir", "")
        if render_id not in rd:
            continue
        ts = r.get("posted_at") or r.get("timestamp")
        if not ts:
            continue
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if latest is None or t > latest:
            latest = t
    return latest


def _platforms_hit_for_render(render_id: str, log_rows: list[dict]) -> set[str]:
    """Set of platforms this render successfully posted to (any non-failure status)."""
    hit = set()
    for r in log_rows:
        if r.get("status") in ("failed", "skipped", None):
            continue
        rd = r.get("render_dir", "")
        if render_id in rd:
            plat = r.get("platform")
            if plat:
                hit.add(plat)
    return hit


def _locked_platforms() -> set[str]:
    """Currently locked platforms (read from data/SOCIAL_LOCKDOWN.json).
    Locked platforms can't receive posts → don't wait for them in cleanup."""
    lock_file = ROOT / "data" / "SOCIAL_LOCKDOWN.json"
    if not lock_file.exists():
        return set()
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
    except Exception:
        return set()
    locked = set()
    for plat, entry in data.items():
        if plat.startswith("_"):
            continue
        if isinstance(entry, dict) and entry.get("locked"):
            locked.add(plat)
    return locked


# All platforms our pipeline targets. "linkedin_company" is the dual-post
# second leg — counts as a separate platform for hit-tracking.
ALL_TARGET_PLATFORMS = {
    "x", "threads", "linkedin", "linkedin_company",
    "instagram", "youtube", "tiktok",
}


def is_render_done(render_id: str, log_rows: list[dict],
                   min_age_hours: int = 24) -> tuple[bool, str]:
    """Return (is_done, reason). A render is 'done' when it has hit enough
    platforms AND the last post is older than min_age_hours.

    YOUR DECISION — implement the predicate below. Two valid approaches:

      OPTION A (recommended): "all UNLOCKED platforms hit"
        unlocked = ALL_TARGET_PLATFORMS - _locked_platforms()
        if hit_set >= unlocked AND last_post > min_age_hours ago: done

      OPTION B: "at least N platforms hit"
        if len(hit_set) >= 3 AND last_post > min_age_hours ago: done

    Trade-off:
      A waits for full coverage of currently-postable platforms — adjusts
        if you unlock LinkedIn / X later (those renders become re-targetable).
      B is simpler — deletes after 3 platforms regardless of plan. Won't get
        stuck if a platform changes lock state.

    Args:
      render_id: dir name like 'agentic_russia_hacked_routers_...'
      log_rows: parsed post_log.jsonl rows (already filtered for this render)
      min_age_hours: don't reap until last post is older than this

    Returns:
      (True, reason) if render should be deleted.
      (False, reason) otherwise.
    """
    hit = _platforms_hit_for_render(render_id, log_rows)
    last_post = _last_post_for_render(render_id, log_rows)
    if last_post is None:
        return (False, "never posted")

    age = datetime.now(timezone.utc) - last_post
    if age < timedelta(hours=min_age_hours):
        return (False, f"last post only {int(age.total_seconds()/3600)}h ago (need {min_age_hours}h)")

    # 2026-06-02 (operator: "after all posts finished, 24h from last post, clean
    # it up"): "done" = hit every platform we ACTUALLY target right now, then 24h.
    # Target = the scheduler's PLATFORMS_ENABLED allowlist MINUS any locked ones.
    # The old code waited for ALL_TARGET_PLATFORMS (incl. disabled Threads/TikTok),
    # so renders NEVER reached "done" and the disk filled up. We only wait for the
    # platforms we genuinely post to.
    try:
        from contentops.optimal_times import PLATFORMS_ENABLED
        target = set(PLATFORMS_ENABLED)
    except Exception:
        target = {"instagram", "youtube", "x", "linkedin"}
    target -= _locked_platforms()
    if not target:
        # Nothing enabled to target — age alone (24h) is enough to reap.
        return (True, f"no enabled platforms to wait on; aged {int(age.total_seconds()/3600)}h")
    if target.issubset(hit):
        return (True, f"hit all {len(target)} targeted platforms ({sorted(hit)}) + aged "
                      f"{int(age.total_seconds()/3600)}h")
    missing = target - hit
    return (False, f"missing targeted platforms: {sorted(missing)}")


def _dir_age(render_dir: Path) -> timedelta:
    """Approximate age of the dir based on its mtime."""
    return datetime.now(timezone.utc) - datetime.fromtimestamp(
        render_dir.stat().st_mtime, tz=timezone.utc
    )


def find_expired(*, ttl_days: int = DEFAULT_TTL_DAYS,
                  max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> list[tuple[Path, str]]:
    """Return list of (render_dir, reason) to delete.

    Two reaping conditions:
      1. last_post_ts > ttl_days ago → "posted_more_than_{ttl}d_ago"
      2. no successful post AND dir_age > max_age_days → "orphan_no_post_{age}d"

    Renders younger than TTL are kept.
    """
    if not QUEUE_DIR.exists():
        return []
    rows = _read_post_log()
    now = datetime.now(timezone.utc)
    expired: list[tuple[Path, str]] = []
    # 2026-05-25 — use the is_render_done predicate (operator-configured)
    # instead of simple time-based TTL. A render reaches "done" when it's
    # hit the platforms we expect AND aged past min_age_hours. min_age_hours
    # is derived from ttl_days: 1 day = 24h.
    min_age_hours = max(1, ttl_days * 24)
    for d in sorted(QUEUE_DIR.iterdir()):
        if not d.is_dir():
            continue
        done, reason = is_render_done(d.name, rows, min_age_hours=min_age_hours)
        if done:
            expired.append((d, reason))
            continue
        # Reaped no-post orphans by raw dir age
        last = _last_post_for_render(d.name, rows)
        if last is None:
            dir_age = _dir_age(d)
            if dir_age > timedelta(days=max_age_days):
                expired.append((d, f"never posted, dir age {dir_age.days}d (max={max_age_days}d)"))
    return expired


# Companion dirs to clean when a render is reaped.
# `outputs/remotion_infographics/<slug>/` is where Remotion stages the React/TSX
# project files per render — 50-200 MB each. We delete by slug-matching.
def _related_dirs_for_render(render_id: str) -> list[Path]:
    """Find related artifact dirs for this render across the repo."""
    related: list[Path] = []
    # The render's slug is the part after 'agentic_' prefix in the dir name,
    # with the trailing timestamp stripped.
    slug = render_id
    if slug.startswith("agentic_"):
        slug = slug[len("agentic_"):]
    # Strip trailing _<10-digit timestamp> if present
    import re as _re
    slug = _re.sub(r"_\d{10}$", "", slug)
    # 2026-06-02: the ACTIVE pipelines stage heavy media here (each 20-40 MB MP4
    # + clips + stock images + narration). These are the real disk hogs — the
    # old code only cleaned the retired remotion/animated dirs.
    #   outputs/news/<slug>      — NewsRecapVideo renders (make_news_video.py)
    #   outputs/diagrams/<slug>  — DiagramExplainerVideo renders
    #   outputs/covers/<slug>    — cover stills (small, but tidy anyway)
    for sub in ("news", "diagrams", "covers",
                "remotion_infographics", "animated_infographics"):
        d = ROOT / "outputs" / sub / slug
        if d.exists():
            related.append(d)
    # Also the Remotion public staging dirs (the renderer copies props/audio there)
    for sub in ("news", "diagram"):
        d = (ROOT / "data" / "remotion_renders" / "openai-security-explainer"
             / "public" / "generated" / sub / slug)
        if d.exists():
            related.append(d)
    return related


def cleanup(*, ttl_days: int = DEFAULT_TTL_DAYS,
             max_age_days: int = DEFAULT_MAX_AGE_DAYS,
             apply: bool = False) -> dict:
    """Apply cleanup if apply=True, else dry-run.

    Returns {scanned, expired, deleted, freed_bytes}.
    """
    # 2026-05-25 — orphan outputs/ sweep. The Remotion + legacy renderers
    # stage each render under outputs/<renderer>/<slug>/. When a queue dir
    # gets cleaned, its outputs/ companion was only deleted if the queue
    # dir existed at cleanup time. Renders cleaned BEFORE this code shipped
    # left their outputs/ dirs orphaned. Plus outputs/animated_infographics/
    # is a fully-retired pipeline — every dir there is reapable by age.
    orphan_freed = 0
    orphan_deleted = 0
    queue_slugs = set()
    if QUEUE_DIR.exists():
        for d in QUEUE_DIR.iterdir():
            if d.is_dir():
                # slug = render_id with 'agentic_' prefix + trailing _<ts> stripped
                slug = d.name
                if slug.startswith("agentic_"):
                    slug = slug[len("agentic_"):]
                import re as _re
                slug = _re.sub(r"_\d{10}$", "", slug)
                queue_slugs.add(slug)

    now = datetime.now(timezone.utc)
    # Unified orphan sweep across ALL outputs/<renderer>/ subdirs.
    # Both animated_infographics + remotion_infographics are active
    # renderers staging files per-render-slug. Orphan = slug not in
    # current queue AND directory age > orphan_max_age_days.
    OUTPUTS_RENDERERS = ("animated_infographics", "remotion_infographics")
    orphan_max_age = timedelta(days=max(1, ttl_days))  # match render TTL
    for renderer_name in OUTPUTS_RENDERERS:
        renderer_dir = ROOT / "outputs" / renderer_name
        if not renderer_dir.exists():
            continue
        for d in renderer_dir.iterdir():
            if not d.is_dir():
                continue
            if d.name in queue_slugs:
                continue  # still in active queue
            d_age = now - datetime.fromtimestamp(d.stat().st_mtime, tz=timezone.utc)
            if d_age <= orphan_max_age:
                continue
            try:
                size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            except Exception:
                size = 0
            if apply:
                try:
                    shutil.rmtree(d)
                    orphan_deleted += 1
                    orphan_freed += size
                    log.info(f"DELETED orphan {renderer_name}/{d.name} ({size//1024//1024}MB)")
                except Exception as ex:
                    log.warning(f"failed: {d.name}: {ex}")
            else:
                log.info(f"WOULD DELETE orphan {renderer_name}/{d.name} ({size//1024//1024}MB)")
                orphan_freed += size
                orphan_deleted += 1

    expired = find_expired(ttl_days=ttl_days, max_age_days=max_age_days)
    rows = _read_post_log()   # for tombstone writes during the delete loop
    scanned = sum(1 for d in QUEUE_DIR.iterdir() if d.is_dir()) if QUEUE_DIR.exists() else 0
    freed = 0
    deleted = 0

    # Also clean post_evidence screenshots older than 7 days. The dir was
    # 178MB pre-cleanup — each successful post adds a verify screenshot,
    # each failed attempt adds a stuck-state screenshot. They're useful for
    # the first 24-48h to debug failures, useless after a week.
    evidence_dir = ROOT / "data" / "post_evidence"
    evidence_max_age = timedelta(days=7)
    evidence_freed = 0
    evidence_deleted = 0
    if evidence_dir.exists():
        now = datetime.now(timezone.utc)
        for f in evidence_dir.iterdir():
            if not f.is_file():
                continue
            f_age = now - datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            if f_age > evidence_max_age:
                size = f.stat().st_size
                if apply:
                    try:
                        f.unlink()
                        evidence_deleted += 1
                        evidence_freed += size
                    except Exception:
                        pass
                else:
                    evidence_deleted += 1
                    evidence_freed += size

    for d, reason in expired:
        # Compute total size = render dir + all related companion dirs
        # (Remotion source under outputs/remotion_infographics/<slug>/, etc).
        # This is where the BIG disk savings come from — outputs/ was 1.3GB
        # pre-cleanup vs 105MB for the queue dirs.
        related = _related_dirs_for_render(d.name)
        all_dirs = [d] + related
        try:
            size = sum(
                f.stat().st_size
                for path in all_dirs if path.exists()
                for f in path.rglob("*") if f.is_file()
            )
        except Exception:
            size = 0
        if apply:
            # 2026-06-02: write the TOMBSTONE *before* deleting the files, so even
            # if the rmtree partially fails the dedup tracker still records that
            # this render was posted + reaped → the planner/publisher never
            # re-renders or re-posts it. post_log.jsonl (the primary tracker) is
            # NEVER touched by cleanup; this tombstone is belt-and-suspenders.
            _write_tombstone(d.name, rows)
            ok_all = True
            for path in all_dirs:
                try:
                    if path.exists():
                        shutil.rmtree(path)
                except Exception as ex:
                    log.warning(f"failed to delete {path.name}: {type(ex).__name__}: {ex}")
                    ok_all = False
            if ok_all:
                deleted += 1
                freed += size
                related_str = f" + {len(related)} related" if related else ""
                log.info(f"DELETED {d.name} ({size//1024//1024}MB{related_str}) — {reason}")
        else:
            related_str = f" + {len(related)} related dirs" if related else ""
            log.info(f"WOULD DELETE {d.name} ({size//1024//1024}MB{related_str}) — {reason}")
            freed += size
            deleted += 1
    return {
        "scanned": scanned,
        "expired_count": len(expired),
        "evidence_deleted": evidence_deleted,
        "evidence_freed_mb": evidence_freed // 1024 // 1024,
        "orphan_outputs_deleted": orphan_deleted,
        "orphan_outputs_freed_mb": orphan_freed // 1024 // 1024,
        "deleted": deleted,
        "freed_bytes": freed,
        "freed_mb": freed // 1024 // 1024,
        "applied": apply,
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="contentops.cleanup")
    ap.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS,
                    help=f"Days to keep a render after its latest post (default: {DEFAULT_TTL_DAYS})")
    ap.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                    help=f"Days to keep an orphan render that never posted (default: {DEFAULT_MAX_AGE_DAYS})")
    ap.add_argument("--apply", action="store_true",
                    help="Actually delete (default is dry-run)")
    args = ap.parse_args()
    # 2026-05-27 — honor unified state. Cleanup deletes files; respecting STOP
    # is the safe default. Operator can still run with --apply manually if they
    # explicitly want a one-off cleanup while stopped (it's gated to apply mode).
    if args.apply:
        try:
            from contentops.app_state import should_run
            ok, reason = should_run()
            if not ok:
                print(f"NOT RUNNING — cleanup skipped. reason={reason}")
                return 0
        except Exception:
            pass
    result = cleanup(ttl_days=args.ttl_days, max_age_days=args.max_age_days, apply=args.apply)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== cleanup [{mode}] ===")
    print(f"scanned: {result['scanned']} dirs")
    print(f"expired: {result['expired_count']}")
    print(f"deleted render dirs:    {result['deleted']}")
    print(f"freed from renders:     {result['freed_mb']} MB")
    print(f"old screenshots reaped: {result.get('evidence_deleted', 0)} ({result.get('evidence_freed_mb', 0)} MB)")
    print(f"orphan outputs reaped:  {result.get('orphan_outputs_deleted', 0)} ({result.get('orphan_outputs_freed_mb', 0)} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
