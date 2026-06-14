"""Time-based off switch for ContentOps.

Operator can pause everything by writing data/CONTENTOPS_PAUSED.json with a
`paused_until` ISO timestamp. The publisher / agentic loop / Chrome watchdog
ALL check this before doing anything destructive (posting, rendering,
relaunching Chrome).

Auto-resume: when `paused_until` < now, the next check DELETES the file and
returns False — so the system seamlessly resumes without operator action.

Why time-based vs binary on/off (like SOCIAL_KILL_SWITCH):
  - "Paused until meeting ends at 10:10" is a known intent → encode the
    deadline, walk away. No risk of forgetting to re-enable.
  - Binary kill switches require manual cleanup. People forget. Pipelines
    sit dead for days.
  - The format below also supports `"paused_until": null` for indefinite
    pauses (effectively binary) — when you genuinely don't know when
    you'll resume.

File format (data/CONTENTOPS_PAUSED.json):
  {
    "paused_until": "2026-05-25T14:10:00Z",  // or null for indefinite
    "paused_at":    "2026-05-25T12:42:00Z",
    "reason":       "Meeting until 10:10 AM EDT"
  }

Usage:
  from contentops.pause_switch import is_paused, pause_info
  if is_paused():
      info = pause_info()
      print(f"PAUSED — resumes at {info['paused_until']}: {info['reason']}")
      sys.exit(0)
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PAUSE_FILE = ROOT / "data" / "CONTENTOPS_PAUSED.json"


def pause_info() -> dict[str, Any] | None:
    """Return the current pause config (parsed) or None if no pause."""
    if not PAUSE_FILE.exists():
        return None
    try:
        return json.loads(PAUSE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def is_paused() -> bool:
    """Check if ContentOps is currently paused.

    Side effect: if `paused_until` is in the PAST, deletes the file and
    returns False (auto-resume). This means the next cron tick after the
    deadline naturally re-enables the system — no manual cleanup needed.

    `paused_until: null` = indefinite pause (file must be manually deleted
    or edited to resume).
    """
    info = pause_info()
    if info is None:
        return False
    until = info.get("paused_until")
    # Indefinite pause: file present, no deadline → stay paused
    if until is None:
        return True
    try:
        deadline = datetime.fromisoformat(until.replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
    except Exception:
        # Malformed timestamp → safer to assume paused
        return True
    now = datetime.now(timezone.utc)
    if now >= deadline:
        # Deadline passed — auto-clean the file and resume
        try:
            PAUSE_FILE.unlink()
        except Exception:
            pass
        return False
    return True


def pause(until_utc: datetime | str | None, reason: str = "") -> None:
    """Programmatically write a pause file. Used by dashboard / CLI / etc.

    until_utc=None creates an indefinite pause.
    """
    if isinstance(until_utc, datetime):
        until_str = until_utc.astimezone(timezone.utc).isoformat()
    elif isinstance(until_utc, str):
        until_str = until_utc
    else:
        until_str = None
    PAUSE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PAUSE_FILE.write_text(
        json.dumps({
            "paused_until": until_str,
            "paused_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
        }, indent=2),
        encoding="utf-8",
    )


def resume() -> None:
    """Clear any pause file — system resumes immediately."""
    try:
        PAUSE_FILE.unlink()
    except FileNotFoundError:
        pass
