"""Unified ContentOps run/pause/stop state — single source of truth.

Operator complaint 2026-05-27: "i dont want when i am not using the content
ops it keep doing stuff in background ... best way to pause resume stop idle
... that effect the whole [contentops] but not other apps that using share
stuff" (Ollama / llama-server shared with CareerOps).

DESIGN
======
Single state file: data/CONTENTOPS_STATE.json with one of three statuses.

    {
      "status":  "running" | "paused" | "stopped",
      "since":   "2026-05-27T03:00:00Z",
      "until":   "2026-05-27T04:00:00Z"   (or null = indefinite),
      "reason":  "operator-set | launcher-closed | overnight-cooldown | …"
    }

EFFECT ON CONTENTOPS SCRIPTS
============================
Every script (cron + manual) calls `should_run()` at startup. Returns:
  (True,  None)                  → status == "running" → proceed
  (False, "paused:<reason>")     → status == "paused"  → skip cleanly
  (False, "stopped:<reason>")    → status == "stopped" → skip cleanly

Scripts that should call this:
  • scripts/nightly_publisher.py
  • contentops/publish_now.py
  • scripts/agentic_24x7.* (the OODA cycle)
  • contentops/creator_harvest
  • scripts/scrape_inspiration.bat (Python entrypoint)
  • contentops/motion_diagram_daily
  • scripts/archive_sweep.py
  • scripts/chrome-debug-smart-watchdog.ps1 (via the JSON file directly)

WHAT IS NOT TOUCHED
===================
  • Ollama on port 11434 — shared with CareerOps Auto Apply, SisterProject
  • llama-server on port 8080 — shared with CareerOps + SisterProject council
  • Career OPS auto_apply.py — independent product
  • SisterProject commercial / OSS / SisterProject — different products
  These run independently. STOPPING ContentOps means ContentOps scripts
  exit early — but the LLM servers keep serving CareerOps requests.

STATE TRANSITIONS
=================
  running → paused (until=T)      via pause_for_minutes(N) — auto-resume
  running → paused (until=null)   via pause_indefinitely() — RUN req'd
  running → stopped               via stop() — RUN req'd
  paused/stopped → running        via start()
  paused (until=T elapsed)        → auto-transitions to running on read

BACKWARD COMPATIBILITY
======================
The legacy pause_switch.py + data/CONTENTOPS_PAUSED.json still work — if
CONTENTOPS_PAUSED.json exists, `should_run()` returns False with reason
"legacy-paused". Going forward, all new code should use this module.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = ROOT / "data" / "CONTENTOPS_STATE.json"
LEGACY_PAUSE_FILE = ROOT / "data" / "CONTENTOPS_PAUSED.json"  # honored for back-compat

# State string constants — avoid typos
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_STOPPED = "stopped"
_VALID_STATUSES = {STATUS_RUNNING, STATUS_PAUSED, STATUS_STOPPED}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def read_state() -> dict[str, Any]:
    """Return the current state dict.

    If the file is missing, returns default {status: 'running', ...} — the
    "no file means running" convention keeps the system live by default
    so a fresh install doesn't accidentally idle forever.

    Auto-transition: if status='paused' AND until is in the past, this
    function REWRITES the file to status='running' and returns the new
    state. That makes the auto-resume behavior atomic with the read.
    """
    if not STATE_FILE.exists():
        return {
            "status": STATUS_RUNNING,
            "since": _iso(_now()),
            "until": None,
            "reason": "default (no state file)",
        }
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        # Corrupt file → safe default
        return {
            "status": STATUS_RUNNING,
            "since": _iso(_now()),
            "until": None,
            "reason": "default (state file corrupt — recover by writing fresh)",
        }
    # Auto-resume: paused with expired until → flip to running
    if data.get("status") == STATUS_PAUSED:
        until_dt = _parse_iso(data.get("until") or "")
        if until_dt and _now() >= until_dt:
            new_state = {
                "status": STATUS_RUNNING,
                "since": _iso(_now()),
                "until": None,
                "reason": f"auto-resumed (pause expired at {data.get('until')})",
            }
            _write_state(new_state)
            return new_state
    return data


def _write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def should_run() -> tuple[bool, str | None]:
    """Primary entry point for every ContentOps script.

    Returns (True, None) when ContentOps is in 'running' state.
    Returns (False, "<status>:<reason>") when paused or stopped — caller
    should exit cleanly with rc=0 (this is NOT an error).

    Honors the legacy CONTENTOPS_PAUSED.json file for backward compat —
    if it exists and signals paused, we treat it as a paused state.
    """
    # Legacy pause file takes precedence — old scripts still write to it
    if LEGACY_PAUSE_FILE.exists():
        try:
            legacy = json.loads(LEGACY_PAUSE_FILE.read_text(encoding="utf-8"))
            until = legacy.get("paused_until")
            if until is None:
                return False, "paused:legacy (indefinite pause via CONTENTOPS_PAUSED.json)"
            until_dt = _parse_iso(until)
            if until_dt and _now() < until_dt:
                return False, f"paused:legacy until {until}"
            # Legacy pause expired — clean up the file
            try:
                LEGACY_PAUSE_FILE.unlink()
            except Exception:
                pass
        except Exception:
            pass

    state = read_state()
    status = state.get("status", STATUS_RUNNING)
    if status == STATUS_RUNNING:
        return True, None
    reason = state.get("reason") or ""
    return False, f"{status}:{reason}"


# ── Operator-facing transitions ────────────────────────────────────────────

def start(reason: str = "operator-set") -> dict[str, Any]:
    """Transition to running state. Clears any pause/stop."""
    state = {
        "status": STATUS_RUNNING,
        "since": _iso(_now()),
        "until": None,
        "reason": reason,
    }
    _write_state(state)
    # Also clean up legacy file
    try:
        LEGACY_PAUSE_FILE.unlink()
    except FileNotFoundError:
        pass
    return state


def pause_for_minutes(minutes: int, reason: str = "operator-set") -> dict[str, Any]:
    """Pause until now + minutes. Auto-resume on read."""
    until = _now() + timedelta(minutes=int(minutes))
    state = {
        "status": STATUS_PAUSED,
        "since": _iso(_now()),
        "until": _iso(until),
        "reason": reason,
    }
    _write_state(state)
    return state


def pause_indefinitely(reason: str = "operator-set") -> dict[str, Any]:
    """Pause with no auto-resume — operator must explicitly start()."""
    state = {
        "status": STATUS_PAUSED,
        "since": _iso(_now()),
        "until": None,
        "reason": reason,
    }
    _write_state(state)
    return state


def stop(reason: str = "operator-set") -> dict[str, Any]:
    """Hard stop. Operator must explicitly start() to resume.

    Semantically identical to indefinite pause but expresses different
    operator intent: "I'm done for now" vs "I'll be back soon." The
    dashboard surfaces these differently (paused = yellow, stopped = red).
    """
    state = {
        "status": STATUS_STOPPED,
        "since": _iso(_now()),
        "until": None,
        "reason": reason,
    }
    _write_state(state)
    return state


# ── CLI shim ───────────────────────────────────────────────────────────────
# Lets the dashboard / shell scripts call:
#   python -m contentops.app_state status
#   python -m contentops.app_state run
#   python -m contentops.app_state pause 30        # pause 30 min
#   python -m contentops.app_state pause indef
#   python -m contentops.app_state stop

def _cli() -> int:
    import sys
    if len(sys.argv) < 2:
        s = read_state()
        ok, reason = should_run()
        print(json.dumps({"should_run": ok, "blocking_reason": reason, "state": s}, indent=2))
        return 0
    cmd = sys.argv[1].lower()
    reason = os.environ.get("REASON") or " ".join(sys.argv[2:]) or "cli"
    if cmd in ("status", "info"):
        s = read_state()
        ok, r = should_run()
        print(json.dumps({"should_run": ok, "blocking_reason": r, "state": s}, indent=2))
        return 0
    if cmd in ("run", "start", "resume"):
        s = start(reason=reason or "cli-start")
        print(json.dumps(s, indent=2))
        return 0
    if cmd == "pause":
        if len(sys.argv) >= 3 and sys.argv[2].lower() in ("indef", "indefinite", "forever"):
            s = pause_indefinitely(reason=" ".join(sys.argv[3:]) or "cli-pause-indef")
        else:
            try:
                mins = int(sys.argv[2]) if len(sys.argv) >= 3 else 30
            except ValueError:
                mins = 30
            s = pause_for_minutes(mins, reason=" ".join(sys.argv[3:]) or f"cli-pause-{mins}m")
        print(json.dumps(s, indent=2))
        return 0
    if cmd == "stop":
        s = stop(reason=reason or "cli-stop")
        print(json.dumps(s, indent=2))
        return 0
    print(f"unknown command: {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
