"""Per-prospect state machine for LinkedIn outreach.

State files live at data/campaigns/linkedin/outreach/state/<prospect_id>.json.

States (linear progression; some terminal):
    NEW -> APPROVED -> CONNECT_DRAFTED -> CONNECT_SENT
    -> ACCEPTED -> MSG1_DRAFTED -> MSG1_SENT
    -> [MSG1_REPLIED] -> MSG2_DRAFTED -> MSG2_SENT
    -> [MSG2_REPLIED] -> MSG3_DRAFTED -> MSG3_SENT
    -> BOOKED | DECLINED | GHOSTED | ARCHIVED

Why these states:
    - DRAFTED states gate the approval-queue: the dashboard reads state files
      where state == "*_DRAFTED" to know what to show the operator.
    - SENT states record the action fired (with the approval token used).
    - REPLIED states record that the prospect responded -- this triggers the
      next drafter run.
    - Terminal states (BOOKED/DECLINED/GHOSTED/ARCHIVED) take the prospect
      out of all polling queues.

Every transition is appended to state.transitions[] for full audit trail.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.social.outreach_state")

CAMPAIGN_ROOT = Path(__file__).resolve().parents[2] / "data" / "campaigns" / "linkedin" / "outreach"
STATE_DIR = CAMPAIGN_ROOT / "state"
STATE_DIR.mkdir(parents=True, exist_ok=True)

# Valid states (ordered)
STATES = (
    "NEW",
    "APPROVED",
    "CONNECT_DRAFTED",
    "CONNECT_SENT",
    "ACCEPTED",
    "MSG1_DRAFTED",
    "MSG1_SENT",
    "MSG1_REPLIED",
    "MSG2_DRAFTED",
    "MSG2_SENT",
    "MSG2_REPLIED",
    "MSG3_DRAFTED",
    "MSG3_SENT",
    "BOOKED",
    "DECLINED",
    "GHOSTED",
    "ARCHIVED",
)

# Which states are "in flight" (still being worked) vs. terminal
TERMINAL = {"BOOKED", "DECLINED", "GHOSTED", "ARCHIVED"}
DRAFT_STATES = {"CONNECT_DRAFTED", "MSG1_DRAFTED", "MSG2_DRAFTED", "MSG3_DRAFTED"}


def prospect_id_from_url(profile_url: str) -> str:
    """Stable, short ID derived from LinkedIn profile URL."""
    handle = profile_url.rstrip("/").split("/in/")[-1].split("/")[0].split("?")[0]
    if not handle:
        handle = hashlib.sha256(profile_url.encode()).hexdigest()[:12]
    handle = re.sub(r"[^a-zA-Z0-9-]", "-", handle).strip("-")
    return f"p-{handle.lower()[:32]}"


def state_path(prospect_id: str) -> Path:
    return STATE_DIR / f"{prospect_id}.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_prospect(
    profile_url: str,
    *,
    name: str,
    headline: str,
    company: str | None,
    persona: str,
    fit_score: int,
    hooks: dict[str, Any] | None = None,
) -> dict:
    """Create a fresh prospect state file (if it doesn't exist)."""
    pid = prospect_id_from_url(profile_url)
    p = state_path(pid)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    state = {
        "prospect_id": pid,
        "profile_url": profile_url,
        "name": name,
        "headline": headline,
        "company": company,
        "persona": persona,  # "business" or "aiml"
        "fit_score": fit_score,
        "state": "NEW",
        "created_at": _now(),
        "updated_at": _now(),
        "hooks": hooks or {},
        "drafts": {},        # action -> draft text (latest only)
        "sent": {},          # action -> sent metadata
        "replies": [],       # list of {ts, text, classification}
        "transitions": [{"ts": _now(), "from": None, "to": "NEW"}],
        "notes": [],         # operator-visible free-form notes
    }
    p.write_text(json.dumps(state, indent=2), encoding="utf-8")
    log.info(f"init {pid} ({name})")
    return state


def load(prospect_id: str) -> dict | None:
    p = state_path(prospect_id)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save(state: dict) -> None:
    pid = state["prospect_id"]
    state["updated_at"] = _now()
    tmp = state_path(pid).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(state_path(pid))


def transition(state: dict, to_state: str, *, reason: str = "", by: str = "system") -> dict:
    """Move state machine to a new state. Records the transition."""
    if to_state not in STATES:
        raise ValueError(f"Unknown state: {to_state}")
    prev = state["state"]
    state["state"] = to_state
    state["transitions"].append({
        "ts": _now(),
        "from": prev,
        "to": to_state,
        "reason": reason,
        "by": by,
    })
    save(state)
    log.info(f"{state['prospect_id']}: {prev} -> {to_state} ({reason})")
    return state


def add_draft(state: dict, action: str, text: str, context: dict | None = None) -> dict:
    """Stash a draft and transition to *_DRAFTED. Action: connect | msg1 | msg2 | msg3."""
    state.setdefault("drafts", {})
    state["drafts"][action] = {
        "text": text,
        "context": context or {},
        "drafted_at": _now(),
        "draft_hash": hashlib.sha256(text.encode()).hexdigest()[:16],
    }
    save(state)
    new_state = {
        "connect": "CONNECT_DRAFTED",
        "msg1": "MSG1_DRAFTED",
        "msg2": "MSG2_DRAFTED",
        "msg3": "MSG3_DRAFTED",
    }.get(action)
    if new_state:
        transition(state, new_state, reason=f"draft_added:{action}", by="drafter")
    return state


def record_sent(state: dict, action: str, send_result: dict) -> dict:
    """Record a successful send and transition to *_SENT."""
    state.setdefault("sent", {})
    state["sent"][action] = {**send_result, "recorded_at": _now()}
    save(state)
    new_state = {
        "connect": "CONNECT_SENT",
        "msg1": "MSG1_SENT",
        "msg2": "MSG2_SENT",
        "msg3": "MSG3_SENT",
    }.get(action)
    if new_state:
        transition(state, new_state, reason=f"sent:{action}", by="operator-approved")
    return state


def record_reply(state: dict, text: str, classification: dict | None = None) -> dict:
    """Record an incoming reply from this prospect. Bumps state to *_REPLIED."""
    state.setdefault("replies", [])
    state["replies"].append({
        "ts": _now(),
        "text": text,
        "classification": classification or {},
    })
    save(state)
    # Bump to the appropriate REPLIED state based on what was last sent
    last_sent = max(
        (k for k in state.get("sent", {})),
        key=lambda a: state["sent"][a].get("recorded_at", ""),
        default=None,
    )
    new_state = {
        "msg1": "MSG1_REPLIED",
        "msg2": "MSG2_REPLIED",
    }.get(last_sent)
    if new_state and state["state"] not in TERMINAL:
        transition(state, new_state, reason=f"reply_to:{last_sent}", by="inbox-poller")
    # Auto-terminal on classification signals
    if classification:
        cat = classification.get("category")
        if cat == "decline":
            transition(state, "DECLINED", reason="reply_classified:decline", by="classifier")
        elif cat == "booked":
            transition(state, "BOOKED", reason="reply_classified:booked", by="classifier")
    return state


def list_in_state(states: list[str] | str) -> list[dict]:
    """Return all prospect states currently in the given state(s)."""
    if isinstance(states, str):
        states = [states]
    states_set = set(states)
    out = []
    for p in STATE_DIR.glob("p-*.json"):
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
            if s.get("state") in states_set:
                out.append(s)
        except Exception:
            continue
    return out


def all_prospects() -> list[dict]:
    out = []
    for p in STATE_DIR.glob("p-*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def summary() -> dict:
    """Counts by state across all prospects."""
    counts: dict[str, int] = {s: 0 for s in STATES}
    for s in all_prospects():
        st = s.get("state", "NEW")
        counts[st] = counts.get(st, 0) + 1
    return {"total": sum(counts.values()), "by_state": counts}
