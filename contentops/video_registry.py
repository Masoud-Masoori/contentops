"""video_registry.py — the AUTHORITATIVE per-video × per-platform tracker.

Operator complaint (2026-06-02): "you keep re-sending previous videos. you should
have a tracker for every video — when it was made, which platforms it went to or
not, and which one you should upload."

This is that tracker. It is DERIVED (not a parallel hand-maintained file that can
drift) from two facts already on disk:
  • post_log.jsonl   → every post event (render, platform, status, time, url)
  • render dirs       → what videos exist + when they were made (manifest/mtime)

It classifies each (video, platform) into exactly one state, using the SAME
hard-block rules as publish_now (imported, single source of truth):
  posted   — landed (status in HARD_BLOCK: posted/verify_failed/unknown/…) → NEVER re-post
  pending  — a target platform with no posted row yet (or only a retryable failure)
  failed   — last attempt failed and is retry-eligible (will be retried, not duped)

`pending_work()` answers the operator's exact question — "which videos should I
upload, and to where" — by returning only the (video, platforms) that still need
posting. The publisher's dedup guard enforces the same rule at dispatch time, so
even a manual run can't double-post.

CLI:
  python -m contentops.video_registry status     # full table: every video, per platform
  python -m contentops.video_registry pending     # only what's left to post
  python -m contentops.video_registry video <id>  # one video's full record
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contentops.publish_now import _status_hard_blocks, _status_retry_eligible

ROOT = Path(__file__).resolve().parents[1]
POST_LOG = ROOT / "data" / "post_log.jsonl"
QUEUE_DIR = ROOT / "data" / "motion_diagram_approval_queue"
OUTPUT_DIRS = [ROOT / "outputs" / "news", ROOT / "outputs" / "diagrams"]
CLEANED_LOG = ROOT / "data" / "cleaned_renders.jsonl"

# The platforms we actually target (mirrors optimal_times.PLATFORMS_ENABLED).
try:
    from contentops.optimal_times import PLATFORMS_ENABLED as _ENABLED
    DEFAULT_TARGETS = sorted(_ENABLED)
except Exception:
    DEFAULT_TARGETS = ["instagram", "youtube", "x", "linkedin"]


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


def _render_id_of(row: dict) -> str:
    return (row.get("render_dir", "").replace("\\", "/").rstrip("/").split("/")[-1])


def canonical_slug(render_id: str) -> str:
    """Collapse the many IDs of the SAME video to one canonical slug. A video is
    rendered to outputs/<slug>/ then staged to the queue as agentic_<slug>_<ts>/;
    posts log against the queue id. Stripping the 'agentic_' prefix + a trailing
    _<10-digit timestamp> merges them so the registry has ONE record per video
    (no phantom 'unposted' twin that would trigger a duplicate)."""
    import re
    s = render_id
    if s.startswith("agentic_"):
        s = s[len("agentic_"):]
    s = re.sub(r"_\d{10}$", "", s)
    # Truncate to a stable prefix. The queue dir name caps at ~80 chars INCLUDING
    # the agentic_ prefix + _<ts>, so its slug is cut shorter than the outputs/
    # copy of the same video. Matching on the first 52 chars absorbs that so both
    # collapse to ONE record. (52 is short enough to survive the worst truncation,
    # long enough that distinct topics — e.g. 'series_2' vs 'series_11' — stay apart.)
    return s[:52]


def _platform_state_from_rows(rows: list[dict], platform: str) -> str:
    """Collapse all post_log rows for ONE (render, platform) into a single state:
    'posted' if any row is a hard-block, else 'failed' if any retry-eligible, else
    'pending'."""
    states = {r.get("status") for r in rows}
    if any(_status_hard_blocks(platform, s) for s in states):
        return "posted"
    if any(_status_retry_eligible(platform, s) for s in states):
        return "failed"
    return "pending"


def _created_at(render_id: str) -> str | None:
    """When the video was made — from manifest.staged_at, else dir mtime."""
    for base in [QUEUE_DIR] + OUTPUT_DIRS:
        d = base / render_id
        mani = d / "manifest.json"
        if mani.exists():
            try:
                m = json.loads(mani.read_text(encoding="utf-8"))
                if m.get("staged_at"):
                    return m["staged_at"]
            except Exception:
                pass
        if d.exists():
            return datetime.fromtimestamp(d.stat().st_mtime, tz=timezone.utc).isoformat()
    return None


def _cleaned_ids() -> set[str]:
    out: set[str] = set()
    if CLEANED_LOG.exists():
        for line in CLEANED_LOG.read_text(encoding="utf-8").splitlines():
            try:
                out.add(json.loads(line).get("render_id"))
            except Exception:
                pass
    return out


def build_registry(targets: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Return {render_id: record}. A record has: topic, created_at, lane,
    platforms{plat: state}, pending[list], done(bool), cleaned(bool)."""
    targets = targets or DEFAULT_TARGETS
    rows = _read_post_log()
    cleaned = _cleaned_ids()

    # group post rows by (CANONICAL slug, platform) — merges the agentic_<slug>_<ts>
    # queue id with the outputs/<slug> id so one video = one record.
    by_sp: dict[str, dict[str, list[dict]]] = {}
    ids_of_slug: dict[str, set[str]] = {}
    for r in rows:
        rid = _render_id_of(r)
        if not rid:
            continue
        slug = canonical_slug(rid)
        by_sp.setdefault(slug, {}).setdefault(r.get("platform", "?"), []).append(r)
        ids_of_slug.setdefault(slug, set()).add(rid)

    # which slugs are still on disk (made but maybe unposted), tracking the real dir id
    on_disk_slugs: dict[str, str] = {}   # slug -> a concrete dir id
    for base in [QUEUE_DIR] + OUTPUT_DIRS:
        if base.exists():
            for d in base.iterdir():
                if d.is_dir():
                    on_disk_slugs.setdefault(canonical_slug(d.name), d.name)
                    ids_of_slug.setdefault(canonical_slug(d.name), set()).add(d.name)

    cleaned_slugs = {canonical_slug(c) for c in cleaned}
    all_slugs = set(by_sp) | set(on_disk_slugs) | cleaned_slugs

    registry: dict[str, dict[str, Any]] = {}
    for slug in sorted(all_slugs):
        plat_states: dict[str, str] = {}
        for plat in targets:
            rs = by_sp.get(slug, {}).get(plat, [])
            plat_states[plat] = _platform_state_from_rows(rs, plat) if rs else "pending"
        is_cleaned = slug in cleaned_slugs
        pending = [] if is_cleaned else [p for p, s in plat_states.items() if s != "posted"]
        # the concrete id to use for posting: prefer a queue/disk dir id
        post_id = on_disk_slugs.get(slug) or sorted(ids_of_slug.get(slug, {slug}))[0]
        registry[slug] = {
            "render_id": post_id,          # the real dir id publish_now should target
            "slug": slug,
            "topic": _topic_of(post_id),
            "created_at": _created_at(post_id),
            "platforms": plat_states,
            "pending": pending,
            "done": (len(pending) == 0),
            "cleaned": is_cleaned,
            "on_disk": slug in on_disk_slugs,
        }
    return registry


def _topic_of(render_id: str) -> str:
    for base in [QUEUE_DIR] + OUTPUT_DIRS:
        mani = base / render_id / "manifest.json"
        if mani.exists():
            try:
                return json.loads(mani.read_text(encoding="utf-8")).get("topic") or render_id
            except Exception:
                pass
    return render_id


def pending_work(targets: list[str] | None = None) -> list[dict[str, Any]]:
    """The operator's question answered: which videos still need posting + where.
    Returns [{render_id, topic, pending:[platforms], created_at}] for on-disk,
    not-cleaned videos that still have unposted target platforms."""
    reg = build_registry(targets)
    work = []
    for rec in reg.values():
        if rec["cleaned"] or not rec["on_disk"]:
            continue
        if rec["pending"]:
            work.append({"render_id": rec["render_id"], "topic": rec["topic"],
                         "pending": rec["pending"], "created_at": rec["created_at"]})
    # newest first
    work.sort(key=lambda w: (w["created_at"] or ""), reverse=True)
    return work


def _cli() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace") if sys.stdout else None
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"

    if cmd == "pending":
        work = pending_work()
        print(f"=== VIDEOS STILL TO POST ({len(work)}) ===")
        for w in work:
            print(f"  {(w['created_at'] or '?')[:16]}  {w['topic'][:48]:<48}  -> {','.join(w['pending'])}")
            print(f"      {w['render_id']}")
        if not work:
            print("  (nothing pending — all on-disk videos fully posted)")
        return 0

    if cmd == "video" and len(sys.argv) > 2:
        reg = build_registry()
        rec = reg.get(sys.argv[2])
        print(json.dumps(rec, indent=2, ensure_ascii=False) if rec else "not found")
        return 0

    # default: status table
    reg = build_registry()
    print(f"=== VIDEO REGISTRY ({len(reg)} videos)  targets={DEFAULT_TARGETS} ===")
    hdr = f"{'made':<16} {'done':<5} " + " ".join(f"{p[:3]:<4}" for p in DEFAULT_TARGETS) + "  topic"
    print(hdr); print("-" * len(hdr))
    for rec in sorted(reg.values(), key=lambda r: (r["created_at"] or ""), reverse=True):
        if rec["cleaned"]:
            continue  # cleaned = gone; skip from the live table
        made = (rec["created_at"] or "?")[:16]
        done = "YES" if rec["done"] else "no"
        cells = " ".join(
            {"posted": " OK ", "failed": "fail", "pending": " .. "}.get(rec["platforms"][p], " ?? ")
            for p in DEFAULT_TARGETS
        )
        print(f"{made:<16} {done:<5} {cells}  {rec['topic'][:44]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
