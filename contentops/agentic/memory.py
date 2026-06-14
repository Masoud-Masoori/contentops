"""MEMORY phase — persist outcomes for learning + audit.

Two stores:
  data/agentic/outcomes.jsonl   — append-only event log (every cycle)
  data/agentic/weights.json     — learned routing weights (updated on feedback)

Outcomes schema:
  {
    "cycle_id": "uuid",
    "started_at": "iso",
    "finished_at": "iso",
    "action": {...},          # what we planned
    "route":  {...},          # which tools we picked
    "evaluation": {...},      # the score breakdown
    "human_feedback": null,   # filled later by operator approve/reject
    "elapsed_s": 123.4,
  }
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
AGENTIC_DIR = ROOT / "data" / "agentic"
OUTCOMES_LOG = AGENTIC_DIR / "outcomes.jsonl"
WEIGHTS_FILE = AGENTIC_DIR / "weights.json"

AGENTIC_DIR.mkdir(parents=True, exist_ok=True)


def remember(action: dict[str, Any], route: dict[str, Any],
             exec_result: dict[str, Any], evaluation: dict[str, Any],
             elapsed_s: float, cycle_id: str | None = None) -> str:
    """Persist a complete cycle outcome. Returns the cycle_id."""
    cid = cycle_id or str(uuid.uuid4())[:12]
    record = {
        "cycle_id": cid,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": _scrub(action),
        "route": {
            "renderer_id": (route.get("renderer") or {}).get("id"),
            "tts_id": (route.get("tts") or {}).get("id"),
            "llm_id": (route.get("llm") or {}).get("id"),
        },
        "exec": {
            "ok": exec_result.get("ok"),
            "elapsed_s": exec_result.get("elapsed_s"),
            "error": exec_result.get("error"),
            "artifact_paths": exec_result.get("artifacts", {}),
        },
        "evaluation": evaluation,
        "elapsed_s": round(elapsed_s, 1),
        "human_feedback": None,
    }
    with OUTCOMES_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, default=str) + "\n")
    return cid


def recall_outcomes(limit: int = 30) -> list[dict[str, Any]]:
    """Return the last N outcome records (oldest -> newest)."""
    if not OUTCOMES_LOG.exists():
        return []
    out = []
    for line in OUTCOMES_LOG.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def add_human_feedback(cycle_id: str, feedback: str, rating: int | None = None) -> bool:
    """Append-only update: write a new record annotating an existing cycle_id.
    (jsonl is append-only — we don't rewrite the prior record.)"""
    if not cycle_id:
        return False
    record = {
        "type": "human_feedback",
        "cycle_id": cycle_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "feedback": feedback,
        "rating": rating,
    }
    with OUTCOMES_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return True


def load_weights() -> dict[str, float]:
    """Routing weights, [0,1]. Higher = preferred. Used to bias `route.select_route`."""
    if not WEIGHTS_FILE.exists():
        return {}
    try:
        return json.loads(WEIGHTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def update_weights(weights: dict[str, float]) -> None:
    WEIGHTS_FILE.write_text(json.dumps(weights, indent=2), encoding="utf-8")


def _scrub(d: Any) -> Any:
    """Remove non-serializable / huge fields from the action dict before storing."""
    if isinstance(d, dict):
        return {k: _scrub(v) for k, v in d.items()
                if k not in ("_path",) and not k.startswith("_")}
    if isinstance(d, list):
        return [_scrub(v) for v in d]
    try:
        json.dumps(d)
        return d
    except Exception:
        return str(d)
