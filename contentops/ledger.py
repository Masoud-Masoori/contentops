"""Shipped-content ledger + duplicate detection.

Single source of truth for "what have we already made / posted" so the agentic
loop never:
  (a) ships the same topic twice,
  (b) reuses an old script / visual / voiceover under a new wrapper
      (CLAUDE.md rule #7: "Do not reuse old video assets with new voiceovers"),
  (c) re-posts the same render to a platform it already went to.

Backed by the same SQLite DB as db.py (data/contentops.db), table
`shipped_ledger`. Status lifecycle: generated -> reviewed -> posted -> analysed.

The dedup verdict is intentionally three-valued so the operator stays in control
(CLAUDE.md rule #7: "reject it OR require explicit approval"):
  - "duplicate"      -> hard block (exact topic, or a reused asset hash)
  - "near_duplicate" -> needs explicit approval (high overlap / shared key term
                        within a recency window)
  - "ok"             -> fresh, proceed

Tunables (env):
  CONTENTOPS_DEDUP_RECENCY_DAYS  (default 14) — window for near-dup checks
  CONTENTOPS_DEDUP_JACCARD       (default 0.6) — content-word overlap threshold
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import db

ROOT = Path(__file__).resolve().parents[1]

VALID_STATUSES = ("generated", "reviewed", "posted", "analysed")


# ── time helpers ─────────────────────────────────────────────────────────────

def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> str:
    return _now_dt().isoformat()


def _parse(ts: str | None) -> datetime:
    if not ts:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ── hashing (stable, content-based) ──────────────────────────────────────────

def text_hash(text: str) -> str:
    """Hash of narration/script text, whitespace- and case-normalized so trivial
    reformatting still collides (catches 'same script, new wrapper')."""
    norm = re.sub(r"\s+", " ", (text or "")).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def json_hash(obj: Any) -> str:
    """Hash of a JSON-able visual spec, key-order independent."""
    blob = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def file_hash(path: str | Path) -> str | None:
    """Hash raw bytes of an artifact (wav/png/mp4). None if file is missing."""
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ── topic normalization (dedup) ──────────────────────────────────────────────

# Filler words that carry no topic signal.
_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "being", "been", "of",
    "for", "to", "in", "on", "at", "by", "as", "and", "or", "not", "no", "vs",
    "versus", "why", "what", "how", "when", "where", "who", "which", "your",
    "you", "with", "from", "this", "that", "it", "its", "do", "does", "did",
    "get", "gets", "getting", "got", "need", "needs", "needed", "use", "uses",
    "using", "used", "into", "about", "more", "than", "then", "so", "but",
    "can", "will", "just", "really", "actually", "should", "would", "could",
    "isn", "aren", "wasn", "weren", "don", "doesn", "didn", "hasn", "haven",
    "hadn",
}

# Words too generic (on an AI channel) to flag a duplicate on their own.
_GENERIC = {
    "ai", "ml", "llm", "llms", "model", "models", "data", "tech", "system",
    "systems", "app", "apps", "code", "dev", "guide", "explained", "intro",
    "basics", "tips", "tool", "tools", "thing", "things", "stuff", "agent",
    "agents", "engineer", "engineers", "engineering", "server", "web",
    "design", "series", "scaling", "scale", "learn", "learning", "news",
    "roundup", "digest", "daily", "weekly", "month", "year", "day", "new",
    "last", "launch", "launched", "launches", "million", "billion",
    "trillion", "thousand", "hundred",
}

_SHORT_KEY_TERMS = {
    "api", "aws", "crm", "gpu", "gpt", "k8s", "mcp", "rag", "sql", "tpu",
}


def _tokens(topic: str) -> list[str]:
    out: list[str] = []
    for w in re.findall(r"[a-z0-9]+", (topic or "").lower()):
        if w in _STOPWORDS or len(w) < 2:
            continue
        # naive singularize so gpus->gpu, tpus->tpu, agents->agent
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def content_words(topic: str) -> set[str]:
    """Distinct meaningful tokens of a topic (stopwords removed, singularized)."""
    return set(_tokens(topic))


def normalize_topic(topic: str) -> str:
    """Order-independent canonical form used as the exact-dedup key."""
    return " ".join(sorted(content_words(topic)))


def _distinctive(words: set[str]) -> set[str]:
    out: set[str] = set()
    for w in words:
        if w in _GENERIC or w.isdigit():
            continue
        if len(w) >= 4 or w in _SHORT_KEY_TERMS:
            out.add(w)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ── row access ───────────────────────────────────────────────────────────────

def _row_to_dict(r: Any) -> dict[str, Any]:
    d = dict(r)
    for k in ("source_urls", "posts", "engagement"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def _all_rows() -> list[dict[str, Any]]:
    with db.connect() as con:
        rows = con.execute("SELECT * FROM shipped_ledger").fetchall()
    return [_row_to_dict(r) for r in rows]


def get(content_id: str) -> dict[str, Any] | None:
    with db.connect() as con:
        r = con.execute(
            "SELECT * FROM shipped_ledger WHERE content_id=?", (content_id,)
        ).fetchone()
    return _row_to_dict(r) if r else None


def all_entries(limit: int = 100) -> list[dict[str, Any]]:
    with db.connect() as con:
        rows = con.execute(
            "SELECT * FROM shipped_ledger ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


# ── write API ────────────────────────────────────────────────────────────────

def record_generated(
    content_id: str,
    topic: str,
    *,
    source_urls: list[str] | None = None,
    script_hash: str | None = None,
    visual_hash: str | None = None,
    voiceover_hash: str | None = None,
    template: str | None = None,
    renderer: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Insert (or refresh) a ledger entry at status 'generated'.

    Idempotent on content_id — re-recording the same render updates its hashes
    without creating a duplicate row or resetting a later status. `created_at`
    may be supplied for backfill (so the recency window reflects the real ship
    date); on conflict the original created_at is preserved.
    """
    ts = _now()
    created = created_at or ts
    with db.connect() as con:
        con.execute(
            """INSERT INTO shipped_ledger
                 (content_id, topic, topic_norm, source_urls, script_hash,
                  visual_hash, voiceover_hash, template, renderer, status,
                  posts, engagement, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?, 'generated', '[]', NULL, ?, ?)
               ON CONFLICT(content_id) DO UPDATE SET
                 topic=excluded.topic,
                 topic_norm=excluded.topic_norm,
                 source_urls=COALESCE(excluded.source_urls, shipped_ledger.source_urls),
                 script_hash=COALESCE(excluded.script_hash, shipped_ledger.script_hash),
                 visual_hash=COALESCE(excluded.visual_hash, shipped_ledger.visual_hash),
                 voiceover_hash=COALESCE(excluded.voiceover_hash, shipped_ledger.voiceover_hash),
                 template=COALESCE(excluded.template, shipped_ledger.template),
                 renderer=COALESCE(excluded.renderer, shipped_ledger.renderer),
                 updated_at=excluded.updated_at""",
            (content_id, topic, normalize_topic(topic),
             json.dumps(source_urls or []), script_hash, visual_hash,
             voiceover_hash, template, renderer, created, ts),
        )
    return get(content_id)  # type: ignore[return-value]


def _set_status(content_id: str, status: str) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"invalid status {status!r}; expected one of {VALID_STATUSES}")
    with db.connect() as con:
        con.execute(
            "UPDATE shipped_ledger SET status=?, updated_at=? WHERE content_id=?",
            (status, _now(), content_id),
        )


def mark_reviewed(content_id: str) -> None:
    _set_status(content_id, "reviewed")


def mark_posted(content_id: str, platform: str, url: str | None = None) -> None:
    """Append a post record and advance status to 'posted'."""
    entry = get(content_id)
    posts = entry.get("posts") if entry else None
    if not isinstance(posts, list):
        posts = []
    posts.append({"platform": platform, "url": url, "posted_at": _now()})
    with db.connect() as con:
        con.execute(
            "UPDATE shipped_ledger SET posts=?, status='posted', updated_at=? WHERE content_id=?",
            (json.dumps(posts), _now(), content_id),
        )


def mark_analysed(content_id: str, engagement: dict[str, Any]) -> None:
    """Record engagement metrics and advance status to 'analysed'."""
    with db.connect() as con:
        con.execute(
            "UPDATE shipped_ledger SET engagement=?, status='analysed', updated_at=? WHERE content_id=?",
            (json.dumps(engagement), _now(), content_id),
        )


# ── duplicate detection ──────────────────────────────────────────────────────

def check_duplicate(
    topic: str | None = None,
    *,
    script_hash: str | None = None,
    visual_hash: str | None = None,
    voiceover_hash: str | None = None,
    exclude_content_id: str | None = None,
    recency_days: int | None = None,
    jaccard_threshold: float | None = None,
) -> dict[str, Any]:
    """Return {verdict, reason, match} where verdict is
    'duplicate' | 'near_duplicate' | 'ok'.

    Hard 'duplicate' fires for an exact (normalized) topic match at ANY age, or
    a reused asset hash at any age. 'near_duplicate' fires only within the
    recency window (high content-word overlap, subset relationship, or a shared
    distinctive key term — e.g. "...GPUs and TPUs" vs "...Google's TPU").
    """
    recency_days = int(os.environ.get("CONTENTOPS_DEDUP_RECENCY_DAYS", recency_days or 14))
    jac_thresh = float(os.environ.get("CONTENTOPS_DEDUP_JACCARD", jaccard_threshold or 0.6))
    rows = _all_rows()

    def _other(r: dict) -> bool:
        return not (exclude_content_id and r["content_id"] == exclude_content_id)

    # 1. Reused asset (any age) — rule #7's hardest line.
    for r in rows:
        if not _other(r):
            continue
        for label, h in (("script", script_hash), ("visual", visual_hash),
                         ("voiceover", voiceover_hash)):
            if h and r.get(f"{label}_hash") == h:
                return {
                    "verdict": "duplicate",
                    "reason": f"reused {label} asset — hash matches {r['content_id']} ('{r['topic']}')",
                    "match": r["content_id"],
                }

    if not topic:
        return {"verdict": "ok", "reason": "", "match": None}

    tnorm = normalize_topic(topic)
    cw = content_words(topic)
    dist = _distinctive(cw)

    # 2. Exact (normalized) topic already shipped — any age.
    for r in rows:
        if _other(r) and tnorm and r["topic_norm"] == tnorm:
            return {
                "verdict": "duplicate",
                "reason": f"same topic already shipped — {r['content_id']} ('{r['topic']}')",
                "match": r["content_id"],
            }

    # 3. Near-duplicate within the recency window.
    cutoff = _now_dt() - timedelta(days=recency_days)
    for r in rows:
        if not _other(r) or _parse(r["created_at"]) < cutoff:
            continue
        rcw = content_words(r["topic"])
        rdist = _distinctive(rcw)
        j = _jaccard(dist, rdist)
        if j >= jac_thresh:
            return {
                "verdict": "near_duplicate",
                "reason": f"high topic overlap (jaccard={j:.2f}) with {r['content_id']} ('{r['topic']}')",
                "match": r["content_id"],
            }
        if dist and rdist and (dist <= rdist or rdist <= dist):
            return {
                "verdict": "near_duplicate",
                "reason": f"topic is a subset of {r['content_id']} ('{r['topic']}')",
                "match": r["content_id"],
            }
        shared = dist & rdist
        # 2026-06-09 FUNNEL FIX: require >=2 shared DISTINCTIVE terms. A single
        # shared word ('docker', 'webhook', 'kubernetes') is topical adjacency,
        # NOT a duplicate — this rule was filtering the ENTIRE viral_queue (68
        # items) to zero fresh items every cycle -> [NOOP] -> no renders -> no
        # posts for days. Genuine overlap is already caught by the jaccard>=0.6
        # and subset checks above; this now only catches topics sharing two-or-
        # more distinctive concepts within the recency window.
        if len(shared) >= 2:
            return {
                "verdict": "near_duplicate",
                "reason": (f"shares key terms {sorted(shared)} with recent "
                           f"{r['content_id']} ('{r['topic']}', <{recency_days}d)"),
                "match": r["content_id"],
            }

    return {"verdict": "ok", "reason": "", "match": None}


def is_fresh(topic: str, **kw: Any) -> bool:
    """Convenience: True only when check_duplicate verdict is 'ok'."""
    return check_duplicate(topic, **kw)["verdict"] == "ok"


# ── backfill (seed history so dedup knows what already shipped) ───────────────

def backfill_from_logs(
    *,
    outcomes_path: str | Path | None = None,
    post_log_path: str | Path | None = None,
    queue_root: str | Path | None = None,
) -> dict[str, int]:
    """Seed the ledger from existing run logs so dedup is aware of already-shipped
    content the moment it's introduced (otherwise the ledger starts blind and the
    next cycle could re-ship today's topics).

    Sources, in order:
      1. queue manifests (data/motion_diagram_approval_queue/*/manifest.json) —
         authoritative render_id <-> topic links for staged/posted items
      2. post_log.jsonl — marks which render_ids actually went out + their URLs
      3. outcomes.jsonl — adds topics that were generated but maybe never staged
    """
    op = Path(outcomes_path) if outcomes_path else ROOT / "data" / "agentic" / "outcomes.jsonl"
    plp = Path(post_log_path) if post_log_path else ROOT / "data" / "post_log.jsonl"
    qroot = Path(queue_root) if queue_root else ROOT / "data" / "motion_diagram_approval_queue"
    stats = {"generated": 0, "posted": 0, "skipped": 0}

    def _iter_jsonl(p: Path):
        if not p.exists():
            return
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue

    # 1+2. render_id -> posts, from post_log
    posted: dict[str, list[tuple[str, str | None, str | None]]] = {}
    for rec in _iter_jsonl(plp):
        if rec.get("status") not in ("posted", "posted_text_only"):
            continue
        rid = Path(rec.get("render_dir", "")).name
        if not rid:
            continue
        posted.setdefault(rid, []).append(
            (rec.get("platform"), rec.get("url"), rec.get("posted_at"))
        )

    if qroot.is_dir():
        for d in sorted(qroot.iterdir()):
            mf = d / "manifest.json"
            if not mf.is_file():
                continue
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            rid = m.get("render_id") or d.name
            topic = (m.get("topic") or "").strip()
            if not topic:
                continue
            act = m.get("agentic_action") or {}
            record_generated(
                rid, topic,
                template=act.get("template") or m.get("lane"),
                renderer=act.get("renderer_id"),
                created_at=m.get("staged_at"),
            )
            stats["generated"] += 1
            seen_plat: set[str] = set()
            for plat, url, _pa in posted.get(rid, []):
                if plat and plat not in seen_plat:
                    mark_posted(rid, plat, url)
                    seen_plat.add(plat)
                    stats["posted"] += 1

    # 3. outcomes — topics generated but not necessarily staged
    for rec in _iter_jsonl(op):
        act = rec.get("action") or {}
        topic = (act.get("topic") or "").strip()
        if not topic:
            continue
        # Skip if this exact topic is already in the ledger (avoid dup rows).
        if check_duplicate(topic)["verdict"] == "duplicate":
            stats["skipped"] += 1
            continue
        cid = rec.get("cycle_id") or ("outc_" + normalize_topic(topic).replace(" ", "_"))[:80]
        record_generated(
            cid, topic,
            template=act.get("template"),
            renderer=(rec.get("route") or {}).get("renderer_id"),
            created_at=rec.get("timestamp"),
        )
        stats["generated"] += 1

    return stats


if __name__ == "__main__":
    import sys
    # Topics can contain emoji (👇 etc.); force UTF-8 so the CLI doesn't crash
    # on the Windows cp1252 console.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "backfill":
        print(json.dumps(backfill_from_logs(), indent=2))
    elif cmd == "list":
        for e in all_entries(int(sys.argv[2]) if len(sys.argv) > 2 else 50):
            posts = e.get("posts") or []
            plats = ",".join(p.get("platform", "?") for p in posts) if isinstance(posts, list) else ""
            print(f"  [{e['status']:9}] {e['content_id'][:48]:48}  {e['topic'][:50]:50}  {plats}")
    elif cmd == "check":
        print(json.dumps(check_duplicate(" ".join(sys.argv[2:])), indent=2))
    elif cmd == "analysed":
        # Ingestion path for engagement metrics -> status 'analysed'.
        # The engagement collector (contentops/engagement/*) is a skeleton today;
        # when it lands it should call ledger.mark_analysed() directly. This CLI
        # is the manual/scripted bridge in the meantime.
        cid = sys.argv[2] if len(sys.argv) > 2 else ""
        metrics = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        mark_analysed(cid, metrics)
        print(json.dumps(get(cid), indent=2, default=str, ensure_ascii=False))
    else:
        print("usage: python -m contentops.ledger "
              "[backfill | list [N] | check <topic> | analysed <content_id> <json>]")
