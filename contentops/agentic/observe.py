"""OBSERVE phase — scan inputs that feed the agent's decision-making.

Inputs scanned:
  - data/viral_queue/*.json       (scored items from scrapers)
  - data/post_log.jsonl           (what we already posted)
  - data/rejections.jsonl         (human-rejected drafts + comments)
  - data/motion_diagram_daily_log.jsonl (recent render outcomes)
  - Platform capacities (from nightly_publisher logic)

Returns a structured "world state" the planner can reason about.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VIRAL_QUEUE = ROOT / "data" / "viral_queue"
POST_LOG = ROOT / "data" / "post_log.jsonl"
REJECTIONS = ROOT / "data" / "rejections.jsonl"
DAILY_LOG = ROOT / "data" / "motion_diagram_daily_log.jsonl"


def _read_jsonl(path: Path, max_lines: int = 500) -> list[dict]:
    if not path.exists():
        return []
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[-max_lines:]:
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _scan_viral_queue() -> list[dict]:
    if not VIRAL_QUEUE.is_dir():
        return []
    items = []
    for p in VIRAL_QUEUE.glob("*.json"):
        try:
            blob = json.loads(p.read_text(encoding="utf-8"))
            blob["_path"] = str(p)
            items.append(blob)
        except Exception:
            continue
    # Sort by score descending
    items.sort(key=lambda b: b.get("score", 0), reverse=True)
    return items


def _platform_recent_counts(post_records: list[dict], window_hours: int = 24) -> dict[str, int]:
    cutoff = time.time() - window_hours * 3600
    counts: dict[str, int] = {}
    for r in post_records:
        if r.get("status") not in ("posted", "unknown"):
            continue
        ts = r.get("posted_at") or r.get("timestamp")
        if not ts:
            continue
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if t < cutoff:
            continue
        p = r.get("platform", "?")
        counts[p] = counts.get(p, 0) + 1
    return counts


def _rejection_patterns(rejections: list[dict], window_days: int = 14) -> dict[str, int]:
    """Count rejection comments grouped by keyword. Lets the planner avoid
    repeating mistakes."""
    cutoff = time.time() - window_days * 86400
    patterns: dict[str, int] = {}
    for r in rejections:
        ts = r.get("timestamp")
        if ts:
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                if t < cutoff:
                    continue
            except Exception:
                pass
        comment = (r.get("comment") or "").lower()
        # Cluster on common rejection words
        for kw in ("overlap", "ugly", "too small", "boring", "robotic", "captcha",
                   "wrong account", "too long", "too dense", "blurry"):
            if kw in comment:
                patterns[kw] = patterns.get(kw, 0) + 1
    return patterns


def observe_state() -> dict[str, Any]:
    """Snapshot the world state at this moment. Returns a dict the planner can read."""
    queue = _scan_viral_queue()
    posts = _read_jsonl(POST_LOG, max_lines=400)
    rejections = _read_jsonl(REJECTIONS, max_lines=200)
    daily = _read_jsonl(DAILY_LOG, max_lines=20)

    state = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "viral_queue_size": len(queue),
        # 2026-05-21: include summary/text + url so plan._is_unverifiable
        # can actually check for article body (previously stripped so the
        # filter rejected everything for "missing body").
        # 2026-05-21 -- widened from queue[:15] to queue[:60]. The top-15
        # slice was dominated by AI-niche items with 20-22 char stub bodies
        # (filtered out as "score/comment metadata only"), starving the
        # planner of viable candidates. The tech_breaking + education items
        # that DO have real bodies (140-360 chars) rank lower in score but
        # are perfectly valid. With 60-item window, planner now sees the
        # full queue and can pick the first eligible by score-then-quality.
        "viral_top_5": [
            {
                "id": q.get("id"),
                "title": q.get("title", "")[:80],
                "score": q.get("score", 0),
                "niche": q.get("niche"),
                "url": q.get("url", ""),
                "summary": q.get("summary") or q.get("text") or "",
            }
            for q in queue[:60]
        ],
        "platform_counts_24h": _platform_recent_counts(posts),
        "post_log_size": len(posts),
        "rejection_patterns": _rejection_patterns(rejections),
        "recent_renders": [
            {"started_at": d.get("started_at"),
             "errors": d.get("errors", []),
             "n_renders": len(d.get("renders", []))}
            for d in daily[-3:]
        ],
    }
    return state


if __name__ == "__main__":
    import json as _j
    print(_j.dumps(observe_state(), indent=2))
