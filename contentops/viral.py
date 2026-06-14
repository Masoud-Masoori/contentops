"""Viral detection — emits alerts when scraped items cross a velocity threshold.

Heuristic signals:
  1. HN engagement hint >= 200 score or >= 100 comments in the summary
  2. Same title (normalized) appears in >= 2 sources within a 24h window
  3. LLM score >= 85 AND the item was scraped in the last hour

Alerts:
  - Windows toast via winotify (pure Python, ctypes — no subprocess, no popup window)
  - Also writes to data/alerts.jsonl for the dashboard to surface
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from . import db

ROOT = Path(__file__).resolve().parents[1]
ALERTS_PATH = ROOT / "data" / "alerts.jsonl"
ALERTED_IDS_PATH = ROOT / "data" / "alerted_item_ids.json"


def _alerted_ids() -> set[int]:
    if not ALERTED_IDS_PATH.exists():
        return set()
    try:
        return set(json.loads(ALERTED_IDS_PATH.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_alerted_ids(ids: set[int]) -> None:
    ALERTED_IDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ALERTED_IDS_PATH.write_text(json.dumps(sorted(ids)), encoding="utf-8")


def _normalize_title(t: str) -> str:
    t = t.lower()
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _cross_source_hits(niche: str, hours: int = 24) -> list[dict[str, Any]]:
    """Return items whose normalized title appears across >= 2 distinct sources."""
    with db.connect() as con:
        rows = con.execute(
            """SELECT * FROM scraped_items
               WHERE niche=? AND scraped_at >= datetime('now', ?)
               ORDER BY scraped_at DESC""",
            (niche, f"-{hours} hours"),
        ).fetchall()
    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        key = _normalize_title(r["title"])[:80]
        if not key:
            continue
        buckets.setdefault(key, []).append(dict(r))
    hits = []
    for key, items in buckets.items():
        sources = {it["source"].split(":", 1)[0] for it in items}
        if len(sources) >= 2:
            hits.append({"normalized": key, "count": len(items), "sources": sorted(sources), "items": items})
    return hits


def _high_engagement() -> list[dict[str, Any]]:
    """HN items with score>=200 or comments>=100 in the last hour."""
    with db.connect() as con:
        rows = con.execute(
            """SELECT * FROM scraped_items
               WHERE source='hn' AND scraped_at >= datetime('now', '-1 hour')""",
        ).fetchall()
    hot = []
    for r in rows:
        summary = r["summary"] or ""
        try:
            parts = dict(p.split("=") for p in summary.split() if "=" in p)
            score = int(parts.get("score", 0))
            comments = int(parts.get("comments", 0))
            if score >= 200 or comments >= 100:
                hot.append({**dict(r), "score": score, "comments": comments})
        except (ValueError, AttributeError):
            continue
    return hot


def _high_scoring_recent(min_score: float = 85.0) -> list[dict[str, Any]]:
    with db.connect() as con:
        rows = con.execute(
            """SELECT * FROM scraped_items
               WHERE score >= ? AND scored_at >= datetime('now', '-1 hour')""",
            (min_score,),
        ).fetchall()
    return [dict(r) for r in rows]


def _toast(title: str, body: str) -> None:
    """Fire a Windows 10/11 toast notification via winotify (pure Python ctypes).

    winotify uses the Windows Runtime COM APIs directly — zero subprocess spawn,
    zero console window. powershell.exe was the previous approach but WinPS 5.x
    ignores CREATE_NO_WINDOW and re-allocates its own console after launch.
    """
    try:
        from winotify import Notification  # type: ignore[import]
        n = Notification(app_id="ContentOps", title=title, msg=body, duration="short")
        n.show()
    except Exception:
        pass  # best-effort — notifications must never block the pipeline


def _write_alert(kind: str, payload: dict[str, Any]) -> None:
    ALERTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with ALERTS_PATH.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "kind": kind,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "payload": payload,
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def scan(niche: str, max_toasts_per_pass: int = 3) -> list[dict[str, Any]]:
    """Run all viral detectors for a niche. Emit toasts + alerts log.

    Deduplicates by item id so we don't re-alert on items already flagged
    in previous passes. Caps toasts per pass to avoid notification spam.
    """
    fired: list[dict[str, Any]] = []
    already = _alerted_ids()
    toasts_fired = 0

    def fire(kind: str, item: dict[str, Any], title: str, body: str) -> None:
        nonlocal toasts_fired
        iid = item.get("id")
        if iid in already:
            return
        if iid is not None:
            already.add(iid)
        if toasts_fired < max_toasts_per_pass:
            _toast(f"[viral/{kind}] {title}", body)
            toasts_fired += 1
        _write_alert(kind, item)
        fired.append({"kind": kind, "title": title, "item_id": iid})

    for item in _high_engagement():
        fire("hn", item, item["title"][:80], f"HN score={item.get('score','?')} comments={item.get('comments','?')}")

    for hit in _cross_source_hits(niche, hours=24):
        first = hit["items"][0]
        fire("cross", first, first["title"][:80], f"Same story on {', '.join(hit['sources'])}")

    for item in _high_scoring_recent(min_score=85.0):
        fire("score", item, item["title"][:80], f"LLM score={item.get('score', 0):.0f}")

    _save_alerted_ids(already)
    return fired


def score_items(niche: str, limit: int = 20) -> int:
    """Score fresh scraped items for a niche, then refresh viral alerts.

    scheduler.py has called this name since the plugin-scraper path was added,
    but the implementation lived in signals.score_niche(). Keeping this wrapper
    prevents scheduler passes from scraping items and leaving score=NULL.
    """
    from . import signals

    scored = signals.score_niche(niche, limit=limit)
    scan(niche)
    return scored


def recent_alerts(limit: int = 20) -> list[dict[str, Any]]:
    if not ALERTS_PATH.exists():
        return []
    lines = ALERTS_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(line) for line in lines if line.strip()]
