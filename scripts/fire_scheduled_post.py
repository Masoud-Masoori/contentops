"""fire_scheduled_post.py — fires at each scheduled slot via Windows Task Scheduler.

Registered as 3 Windows tasks (one per DAILY_SLOT in optimal_times.py):
  ContentOps_Post_0900  → runs at 09:00 EDT
  ContentOps_Post_1300  → runs at 13:00 EDT
  ContentOps_Post_1800  → runs at 18:00 EDT

Each invocation:
  1. Reads data/post_schedule.json
  2. Finds the slot matching the current time (±15 min tolerance)
  3. Honors app_state.should_run() (operator pause/stop kill switch)
  4. Calls publish_now for the slot's render_id + platforms
  5. Marks the slot's status in the plan ("posting" → "posted" | "failed")

Anti-bot: this script is the ONLY mechanism that auto-publishes on a schedule.
The agentic_24x7 cron only renders + stages (per rule #8). Together: cron makes
the videos overnight, planner decides the day's 2-3 picks at 06:00, this script
spreads them across optimal-time windows.

Usage:
  python scripts/fire_scheduled_post.py                  # auto-detect current slot
  python scripts/fire_scheduled_post.py --slot 13:00     # force a specific slot
  python scripts/fire_scheduled_post.py --force-pending  # catch-up a missed slot (ignores ±30min window)
  python scripts/fire_scheduled_post.py --dry-run        # show what would fire
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from contentops import optimal_times as ot
from contentops import app_state

PLAN_PATH = ROOT / "data" / "post_schedule.json"
LOG_PATH = ROOT / "data" / "scheduled_post.log"
KILL_SWITCH = ROOT / "data" / "SOCIAL_KILL_SWITCH"


def _now_hhmm() -> str:
    n = datetime.now()
    return f"{n.hour:02d}:{n.minute:02d}"


def _hhmm_to_minutes(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _find_slot_for_now(plan: dict, tolerance_min: int = 30) -> dict | None:
    """Find the slot whose time is within `tolerance_min` of now. Returns the
    slot dict or None. Tolerance gives slack for Task Scheduler skew + the
    time the script takes to start."""
    now_m = _hhmm_to_minutes(_now_hhmm())
    closest: dict | None = None
    closest_delta = 1 << 30
    for s in plan.get("slots", []):
        if s.get("status") not in (None, "pending"):
            continue
        delta = abs(_hhmm_to_minutes(s["time"]) - now_m)
        if delta < closest_delta and delta <= tolerance_min:
            closest = s
            closest_delta = delta
    return closest


def _find_earliest_pending(plan: dict) -> dict | None:
    """Earliest-by-time pending slot, IGNORING the ±30min window. This is the
    operator catch-up path for a slot missed because the day's plan was
    regenerated after its fire window (root cause of the 2026-06-07 09:00 miss:
    plan stamped 10:39, only slot at 09:00, so every later firer SKIPs). Only
    reachable via --force-pending; the Windows cron path never calls it."""
    pend = [s for s in plan.get("slots", [])
            if s.get("status") in (None, "pending")]
    if not pend:
        return None
    return min(pend, key=lambda s: _hhmm_to_minutes(s["time"]))


def _write_plan_atomic(plan: dict) -> None:
    tmp = PLAN_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PLAN_PATH)


def _log(msg: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{ts}  {msg}\n")
    print(msg)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(prog="fire_scheduled_post")
    ap.add_argument("--slot", default=None,
                    help="Force a specific slot (HH:MM); default = auto-detect from clock")
    ap.add_argument("--dry-run", action="store_true",
                    help="Show what would fire; do not call publish_now")
    ap.add_argument("--force-pending", action="store_true",
                    help="Operator catch-up: fire the EARLIEST pending slot for "
                         "today regardless of the ±30min window. CLI/manual only "
                         "— Windows cron keeps auto-detect.")
    ap.add_argument("--force", action="store_true",
                    help="Operator override (dashboard 'Fire now'): re-fire a slot "
                         "even if its status is already posted/failed. Does NOT "
                         "bypass the social kill switch — that stays the real gate.")
    args = ap.parse_args()

    # 1. Kill switch — operator can pause everything via dashboard
    ok, reason = app_state.should_run()
    if not ok:
        _log(f"SKIP — app_state blocks ({reason})")
        return 0

    # 2. Load today's plan
    if not PLAN_PATH.exists():
        _log("SKIP — no data/post_schedule.json (run contentops.scheduler_plan first)")
        return 0
    try:
        plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    except Exception as ex:
        _log(f"ABORT — plan file unreadable: {ex}")
        return 2

    # 3. Find the slot for now (or the one passed via --slot / --force-pending)
    if args.slot:
        slot = next((s for s in plan.get("slots", []) if s.get("time") == args.slot),
                    None)
        if not slot:
            _log(f"SKIP — no slot found for time {args.slot}")
            return 0
        if slot.get("status") not in (None, "pending") and not args.force:
            _log(f"SKIP — slot {args.slot} already status={slot.get('status')} "
                 f"(not re-firing; use --force / dashboard 'Fire now' to override)")
            return 0
    elif args.force_pending:
        slot = _find_earliest_pending(plan)
        if not slot:
            _log("SKIP — no pending slot to force (--force-pending)")
            return 0
        _log(f"FORCE-PENDING — earliest pending slot {slot['time']} for plan "
             f"date {plan.get('for_date','?')} (±30min window bypassed)")
    else:
        slot = _find_slot_for_now(plan)
        if not slot:
            _log(f"SKIP — no pending slot within ±30min of {_now_hhmm()}")
            return 0

    # 3.5 Social kill switch — a deliberate, file-backed global halt on LIVE
    # posting (data/SOCIAL_KILL_SWITCH). publish_now independently guards this and
    # returns rc=2; checking here lets us record the slot as HELD (kept eligible,
    # status stays "pending") instead of letting that rc=2 land as a misleading
    # "failed". --force does NOT bypass this — the switch is the real gate, and
    # publish_now would HALT anyway. Lift the switch (dashboard toggle) to post.
    if KILL_SWITCH.exists() and not args.dry_run:
        try:
            ks_reason = KILL_SWITCH.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            ks_reason = ""
        slot["blocked_reason"] = ks_reason or "SOCIAL_KILL_SWITCH present"
        slot["blocked_at"] = datetime.now().isoformat(timespec="seconds")
        if slot.get("status") != "posted":
            slot["status"] = "pending"   # keep eligible; do NOT mark terminal
        _write_plan_atomic(plan)
        _log(f"HELD slot {slot['time']} — SOCIAL_KILL_SWITCH present; live posting "
             f"halted. Lift it from the dashboard to enable scheduled posting.")
        return 0

    # 4. Mark as posting BEFORE we fire (so a concurrent fire doesn't double-post)
    slot["status"] = "posting"
    slot["started_at"] = datetime.now().isoformat(timespec="seconds")
    slot.pop("blocked_reason", None)
    slot.pop("blocked_at", None)
    _write_plan_atomic(plan)

    render_id = slot["render_id"]
    platforms = slot["platforms"]
    _log(f"FIRING slot {slot['time']} render={render_id} platforms={platforms} "
         f"lane={slot.get('lane','?')} score={slot.get('score','?')}")

    if args.dry_run:
        ks = " (NOTE: SOCIAL_KILL_SWITCH is ON — a real fire would be HELD)" \
            if KILL_SWITCH.exists() else ""
        _log(f"DRY-RUN — would fire, not calling publish_now{ks}")
        slot["status"] = "pending"   # revert
        _write_plan_atomic(plan)
        return 0

    # 5. Fire publish_now as a subprocess (don't share Chrome/CDP state)
    py = ROOT / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = Path(sys.executable)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    timeout_s = 20 * 60
    if "linkedin" in platforms:
        # Scheduled retries prioritize Maintainer's personal LinkedIn account. The
        # optional company dual-post doubles the upload/verify time and caused
        # the 20m slot runner to kill an in-flight personal post attempt.
        env.setdefault("LINKEDIN_DUAL_POST", "false")
        timeout_s = 35 * 60
    cmd = [str(py), "-m", "contentops.publish_now",
           "--render-id", render_id,
           "--platforms", ",".join(platforms)]
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), env=env,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout_s)
    except subprocess.TimeoutExpired:
        slot["status"] = "failed"
        slot["error"] = f"publish_now timed out > {timeout_s // 60}m"
        _write_plan_atomic(plan)
        _log("FAIL — publish_now timed out")
        return 3

    # 6. Parse publish_now output (last JSON block) for per-platform results
    out_tail = (r.stdout or "")[-4000:]
    posted_count = out_tail.lower().count('"status": "posted"')
    fail_count = (out_tail.lower().count('"status": "failed"')
                  + out_tail.lower().count('"status": "verify_failed"'))
    slot["finished_at"] = datetime.now().isoformat(timespec="seconds")
    slot["posted_count"] = posted_count
    slot["fail_count"] = fail_count
    slot["return_code"] = r.returncode
    slot["status"] = "posted" if posted_count > 0 else "failed"
    _write_plan_atomic(plan)

    _log(f"DONE slot {slot['time']} rc={r.returncode} "
         f"posted={posted_count} failed={fail_count}")
    if r.stderr:
        _log(f"  stderr tail: {r.stderr[-300:]}")
    return 0 if posted_count > 0 else 4


if __name__ == "__main__":
    raise SystemExit(main())
