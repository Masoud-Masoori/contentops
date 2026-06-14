"""Production queue — scripts ready for Claude to pick up and produce.

Scripts above a score threshold (default 85) get enqueued as JSON blobs in
data/production_queue/<script_id>.json. Claude's production-pickup job reads
the oldest, produces the video (using the contentops-director skill), pushes
to Postiz via publisher, and moves the file to data/production_queue/done/.

Status lifecycle (tracked both in SQLite `scripts.status` and filesystem):

    scripts.status   filesystem
    ─────────────── ─────────────────────────────────────
    draft            (no queue entry)
    queued           data/production_queue/<id>.json
    producing        data/production_queue/in_progress/<id>.json
    published        data/production_queue/done/<id>.json
    failed           data/production_queue/failed/<id>.json
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from . import db

ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIR = ROOT / "data" / "production_queue"
IN_PROGRESS_DIR = QUEUE_DIR / "in_progress"
DONE_DIR = QUEUE_DIR / "done"
FAILED_DIR = QUEUE_DIR / "failed"


def _ensure_dirs() -> None:
    for d in (QUEUE_DIR, IN_PROGRESS_DIR, DONE_DIR, FAILED_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _queue_path(script_id: int) -> Path:
    return QUEUE_DIR / f"{script_id}.json"


def _script_row(script_id: int) -> dict[str, Any] | None:
    rows = db.list_scripts(limit=1000)
    for r in rows:
        if r["id"] == script_id:
            d = dict(r)
            d["hashtags"] = json.loads(d.get("hashtags") or "[]")
            return d
    return None


def enqueue(script_id: int) -> Path | None:
    """Add a script to the production queue. Updates scripts.status='queued'."""
    _ensure_dirs()
    row = _script_row(script_id)
    if not row:
        return None
    payload = {
        "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "script": row,
    }
    p = _queue_path(script_id)
    p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    with db.connect() as con:
        con.execute("UPDATE scripts SET status='queued' WHERE id=?", (script_id,))
    return p


def enqueue_top_scored(min_score: float = 85.0) -> list[int]:
    """Enqueue all scripts above a score threshold that aren't already queued.

    Called by the orchestrator after each script-generation pass.
    """
    _ensure_dirs()
    enqueued: list[int] = []
    with db.connect() as con:
        rows = con.execute(
            """SELECT s.id AS script_id, i.score
               FROM scripts s JOIN scraped_items i ON i.id = s.item_id
               WHERE s.status = 'draft' AND i.score >= ?
               ORDER BY i.score DESC""",
            (min_score,),
        ).fetchall()
    for r in rows:
        sid = r["script_id"]
        if not _queue_path(sid).exists():
            if enqueue(sid):
                enqueued.append(sid)
    return enqueued


def pending_ids() -> list[int]:
    _ensure_dirs()
    return sorted(int(p.stem) for p in QUEUE_DIR.glob("*.json"))


def next_pending() -> dict[str, Any] | None:
    """Pop the oldest pending item into in_progress/. Returns its payload."""
    _ensure_dirs()
    files = sorted(QUEUE_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if not files:
        return None
    src = files[0]
    dst = IN_PROGRESS_DIR / src.name
    shutil.move(str(src), str(dst))
    payload = json.loads(dst.read_text(encoding="utf-8"))
    sid = int(dst.stem)
    with db.connect() as con:
        con.execute("UPDATE scripts SET status='producing' WHERE id=?", (sid,))
    payload["_in_progress_path"] = str(dst)
    return payload


def mark_done(script_id: int, render_path: str | None = None, post_result: dict | None = None) -> None:
    _ensure_dirs()
    src = IN_PROGRESS_DIR / f"{script_id}.json"
    dst = DONE_DIR / f"{script_id}.json"
    if src.exists():
        payload = json.loads(src.read_text(encoding="utf-8"))
        payload["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if render_path:
            payload["render_path"] = render_path
        if post_result:
            payload["post_result"] = post_result
        dst.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        src.unlink()
    with db.connect() as con:
        con.execute("UPDATE scripts SET status='published' WHERE id=?", (script_id,))


def mark_failed(script_id: int, error: str) -> None:
    _ensure_dirs()
    src = IN_PROGRESS_DIR / f"{script_id}.json"
    dst = FAILED_DIR / f"{script_id}.json"
    if src.exists():
        payload = json.loads(src.read_text(encoding="utf-8"))
    else:
        payload = {"script_id": script_id}
    payload["failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload["error"] = error
    dst.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    if src.exists():
        src.unlink()
    with db.connect() as con:
        con.execute("UPDATE scripts SET status='failed' WHERE id=?", (script_id,))


def status_summary() -> dict[str, int]:
    _ensure_dirs()
    return {
        "pending": len(list(QUEUE_DIR.glob("*.json"))),
        "in_progress": len(list(IN_PROGRESS_DIR.glob("*.json"))),
        "done": len(list(DONE_DIR.glob("*.json"))),
        "failed": len(list(FAILED_DIR.glob("*.json"))),
    }
