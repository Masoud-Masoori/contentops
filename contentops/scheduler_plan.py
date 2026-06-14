"""Daily post-schedule planner.

Reads approved-but-unposted renders from data/motion_diagram_approval_queue/,
sorts by score and lane, picks 2-3 per day per the rules in optimal_times.py,
and writes the day's plan to data/post_schedule.json.

A separate executor (scripts/fire_scheduled_post.py) reads that plan and fires
each post when its slot time arrives. Together they replace the "fire 3 in
30 min" pattern with a "1 post per slot, spread across the day, optimal-times"
pattern that respects per-platform anti-bot caps.

Operator workflow:
  morning  → operator approves the day's renders from the dashboard (or via
              publish_now --approve <render-id>)
  06:00    → ContentOps_Plan_Day cron fires `python -m contentops.scheduler_plan`
              which writes data/post_schedule.json
  per slot → ContentOps_Post_{0900,1300,1800} fires scripts/fire_scheduled_post.py
              which reads the plan and dispatches the post for THIS slot

Plan format (data/post_schedule.json):
  {
    "generated_at": "2026-05-31T06:00:00-04:00",
    "for_date":     "2026-05-31",
    "slots": [
      {"time": "09:00", "render_id": "...", "platforms": ["x", "instagram"],
       "lane": "education", "score": 84.2, "status": "pending"},
      {"time": "13:00", "render_id": "...", "platforms": ["instagram", "youtube"],
       "lane": "news",      "score": 91.0, "status": "pending"},
      {"time": "18:00", "render_id": "...", "platforms": ["youtube", "x"],
       "lane": "education", "score": 76.5, "status": "pending"}
    ]
  }

Per-slot `status` transitions: "pending" → "posting" → "posted" | "failed".
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import optimal_times as ot

log = logging.getLogger("contentops.scheduler_plan")

ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIR = ROOT / "data" / "motion_diagram_approval_queue"
POST_LOG = ROOT / "data" / "post_log.jsonl"
PLAN_PATH = ROOT / "data" / "post_schedule.json"


def _load_render_meta(render_dir: Path) -> dict[str, Any] | None:
    """Pull lane + score + topic from manifest.json, falling back to news_plan
    / post_payload. Returns None if the render is unreadable or unapproved."""
    mani = render_dir / "manifest.json"
    if not mani.exists():
        return None
    try:
        m = json.loads(mani.read_text(encoding="utf-8"))
    except Exception:
        return None
    # Approval gate: manifest must explicitly say approved (rule #8)
    if not m.get("approved", False):
        return None
    lane = (m.get("lane") or "education").lower()
    # Normalize lane variants (diagram → education for quota purposes)
    if lane in ("diagram", "system_design", "terminal_compare", "viral_list",
                "stat_shock", "myth_vs_reality"):
        lane = "education"
    # Score sourcing — prefer the planner's viral score (signals.py output),
    # fall back to QA score, then to a conservative default.
    score = (
        m.get("score")
        or m.get("qa_score")
        or (m.get("source_item") or {}).get("viral_score")
        or (m.get("qa") or {}).get("score")
        or 75.0
    )
    score = float(score)
    topic = m.get("topic") or m.get("title") or render_dir.name
    return {"render_id": render_dir.name, "lane": lane, "score": score,
            "topic": topic, "dir": str(render_dir)}


def _platforms_already_posted_for(render_id: str) -> set[str]:
    """Return platforms already covered (hard-blocked) for this render's video, so
    the planner never re-schedules them. Uses the same per-platform hard-block
    rule as publish_now; LinkedIn verify_failed stays retryable because recent
    evidence showed those attempts were not visible anywhere."""
    try:
        from contentops.video_registry import build_registry, canonical_slug
        reg = build_registry()
        rec = reg.get(canonical_slug(render_id))
        if rec:
            return {p for p, s in rec["platforms"].items() if s == "posted"}
    except Exception:
        pass
    # Fallback: direct scan with the hard-block status set.
    from contentops.publish_now import _status_hard_blocks
    posted: set[str] = set()
    if not POST_LOG.exists():
        return posted
    for L in POST_LOG.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(L)
            rdir = (r.get("render_dir") or "").replace("\\", "/").rstrip("/")
            platform = r.get("platform", "?")
            if rdir.endswith(render_id) and _status_hard_blocks(platform, r.get("status")):
                posted.add(platform)
        except Exception:
            pass
    return posted


def _render_fully_covered(already: set[str]) -> bool:
    return set(ot.PLATFORMS_ENABLED).issubset(already)


def _assign_slots_to_picks(
    picks: list[dict[str, Any]],
    *,
    slot_times: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Spread picks across DAILY_SLOTS with per-platform anti-bot rules.

    Strategy (simple & deterministic):
      1. Sort picks by score DESC; highest-score gets the prime slot.
      2. Pair news with the 13:00 slot (midday — best for time-sensitive).
      3. Education spread across morning (09:00) + evening (18:00) slots.
      4. Per slot, pick UP TO 3 reliable platforms that:
         (a) are open at that time per PLATFORM_WINDOWS,
         (b) haven't hit their per-day cap from PLATFORM_DAILY_CAP,
         (c) haven't been posted to from the same render already.
    """
    slot_times = slot_times or ot.DAILY_SLOTS
    # Order picks: news first (gets the lunch slot), then education
    news = [p for p in picks if p["lane"] == "news"]
    edu = [p for p in picks if p["lane"] != "news"]
    news.sort(key=lambda p: -p["score"])
    edu.sort(key=lambda p: -p["score"])

    # Slot assignment: prioritize lunch for news; spread edu morning + evening
    assigned: list[dict[str, Any]] = []
    used_slots: set[str] = set()
    if news:
        assigned.append({"_pick": news[0], "time": "13:00"})
        used_slots.add("13:00")
    for p in edu:
        for t in slot_times:
            if t not in used_slots:
                assigned.append({"_pick": p, "time": t})
                used_slots.add(t)
                break
    # Sort by time for clean output
    assigned.sort(key=lambda x: x["time"])

    # Track per-platform daily count as we assign
    platform_count: dict[str, int] = {p: 0 for p in ot.PLATFORM_DAILY_CAP}
    plan_slots: list[dict[str, Any]] = []
    for a in assigned:
        pick = a["_pick"]
        slot_time = a["time"]
        eligible = ot.platforms_eligible_at(slot_time)
        already = _platforms_already_posted_for(pick["render_id"])
        chosen: list[str] = []
        for plat in eligible:
            if plat in already:
                continue
            if platform_count[plat] >= ot.PLATFORM_DAILY_CAP.get(plat, 1):
                continue
            chosen.append(plat)
            platform_count[plat] += 1
            if len(chosen) >= 2:   # 2 platforms per slot — anti-bot
                break
        if not chosen:
            log.warning(f"slot {slot_time} for {pick['render_id']} found no eligible platforms")
            continue
        plan_slots.append({
            "time": slot_time,
            "render_id": pick["render_id"],
            "platforms": chosen,
            "lane": pick["lane"],
            "score": pick["score"],
            "topic": pick["topic"][:100],
            "status": "pending",
        })
    return plan_slots


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _slot_times_for_plan(for_date: str) -> tuple[str, ...]:
    """Use only still-fireable slots when regenerating today's plan late."""
    if for_date != datetime.now().strftime("%Y-%m-%d"):
        return ot.DAILY_SLOTS
    now = datetime.now()
    now_m = now.hour * 60 + now.minute
    slots = tuple(t for t in ot.DAILY_SLOTS if _hhmm_to_minutes(t) >= now_m - 30)
    return slots or ot.DAILY_SLOTS


def build_plan(*, for_date: str | None = None) -> dict[str, Any]:
    """Build (and return) today's posting plan. Caller writes to disk.

    Reads approval queue + post_log, applies optimal_times quota + anti-bot
    rules, returns the plan dict.
    """
    if for_date is None:
        for_date = datetime.now().strftime("%Y-%m-%d")

    # 1. Pull every approved-and-not-fully-posted render from the queue
    candidates: list[dict[str, Any]] = []
    if QUEUE_DIR.exists():
        for d in QUEUE_DIR.iterdir():
            if not d.is_dir():
                continue
            meta = _load_render_meta(d)
            if not meta:
                continue
            already = _platforms_already_posted_for(meta["render_id"])
            # Skip only after every currently enabled platform is hard-covered.
            # LinkedIn verify_failed is retryable, so it must keep the render
            # eligible even if Instagram/YouTube/X already succeeded.
            if _render_fully_covered(already):
                continue
            meta["already_posted"] = list(already)
            candidates.append(meta)

    # 2. Decide quota based on score density
    quotas = ot.lane_quota_for_day(scores=[c["score"] for c in candidates])
    if not quotas:
        log.warning(f"score density too low — no plan generated for {for_date}")
        return {"generated_at": datetime.now(timezone.utc).isoformat(),
                "for_date": for_date, "slots": [],
                "skip_reason": "no qualifying renders (need ≥1 at score ≥60)"}

    # 3. Pick top N per lane per quota — with cross-lane backfill so the day
    # doesn't go half-empty just because one lane's queue is dry. If news has
    # 0 candidates but quota is 1, take an extra education. (Operator intent:
    # 2-3 posts/day; lane mix is a guideline, not a hard requirement.)
    picks: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    by_lane: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        by_lane.setdefault(c["lane"], []).append(c)
    for v in by_lane.values():
        v.sort(key=lambda c: -c["score"])

    target_total = sum(quotas.values())
    # Pass 1: take up to quota per lane
    for lane, n in quotas.items():
        for c in by_lane.get(lane, [])[:n]:
            picks.append(c)
            used_ids.add(c["render_id"])
    # Pass 2: backfill from any lane (highest score first) until we hit total
    if len(picks) < target_total:
        remaining = sorted(
            (c for c in candidates if c["render_id"] not in used_ids),
            key=lambda c: -c["score"],
        )
        for c in remaining[: target_total - len(picks)]:
            picks.append(c)
            used_ids.add(c["render_id"])
            log.info(f"backfill: filling slot with {c['lane']} render "
                     f"(score {c['score']:.0f}) — primary lane queue was dry")

    # 4. Assign slots + platforms
    slot_times = _slot_times_for_plan(for_date)
    plan_slots = _assign_slots_to_picks(picks, slot_times=slot_times)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "for_date": for_date,
        "quota": quotas,
        "candidate_count": len(candidates),
        "slots": plan_slots,
    }


def write_plan(plan: dict[str, Any], out_path: Path = PLAN_PATH) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False),
                        encoding="utf-8")
    return out_path


def _cli() -> int:
    import sys
    # 2026-06-02 — pythonw.exe (used by the 06:00 ContentOps_Plan_Day cron) has
    # NO stdout handle: sys.stdout is None, so the previous unguarded
    # `sys.stdout.reconfigure(...)` raised AttributeError → exit 1 → the plan
    # was NEVER regenerated. Every slot-fire then read a stale plan and skipped.
    # Guard reconfigure AND every print so the planner is pythonw-safe; the
    # plan file write (write_plan, the only thing that matters for the cron) is
    # never gated on console I/O. Also mirror a one-line summary to a log file.
    try:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    def _say(msg: str) -> None:
        try:
            if sys.stdout is not None:
                print(msg)
        except Exception:
            pass

    plan = build_plan()
    path = write_plan(plan)   # <-- the critical side effect; happens regardless

    # Append a durable summary to a log file (works under pythonw — no stdout).
    try:
        log_path = ROOT / "data" / "scheduler_plan.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().isoformat(timespec="seconds")
        n = len(plan.get("slots", []))
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"{ts}  for_date={plan.get('for_date')}  slots={n}  "
                    f"{plan.get('skip_reason','')}\n")
            for s in plan.get("slots", []):
                f.write(f"    {s['time']}  {s['render_id'][:50]}  -> {s.get('platforms')}\n")
    except Exception:
        pass

    _say(json.dumps(plan, indent=2, ensure_ascii=False))
    _say(f"\nplan written to {path}")
    _say(f"slots: {len(plan.get('slots', []))}  ({plan.get('skip_reason','')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
