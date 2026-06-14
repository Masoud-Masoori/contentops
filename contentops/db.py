"""SQLite storage for scraped items, scores, generated scripts, and the
shipped-content ledger (single source of truth for de-duplication)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# Overridable via CONTENTOPS_DB_PATH so tests can point at a throwaway DB
# without touching the real data/contentops.db.
DB_PATH = Path(
    os.environ.get("CONTENTOPS_DB_PATH")
    or (Path(__file__).resolve().parents[1] / "data" / "contentops.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS scraped_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    niche TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    summary TEXT,
    published_at TEXT,
    content_hash TEXT NOT NULL UNIQUE,
    scraped_at TEXT NOT NULL,
    score REAL,
    score_reason TEXT,
    scored_at TEXT,
    status TEXT NOT NULL DEFAULT 'new'  -- new | scored | scripted | rejected
);

CREATE INDEX IF NOT EXISTS idx_items_niche_score ON scraped_items(niche, score DESC);
CREATE INDEX IF NOT EXISTS idx_items_status ON scraped_items(status);

CREATE TABLE IF NOT EXISTS scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES scraped_items(id),
    platform TEXT NOT NULL,             -- tiktok | instagram | youtube_shorts | linkedin | twitter
    duration_sec INTEGER NOT NULL,
    hook TEXT NOT NULL,
    body TEXT NOT NULL,
    cta TEXT NOT NULL,
    hashtags TEXT,                      -- JSON array
    caption TEXT,
    generated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'  -- draft | approved | rendered | published
);

CREATE INDEX IF NOT EXISTS idx_scripts_item ON scripts(item_id);
CREATE INDEX IF NOT EXISTS idx_scripts_status ON scripts(status);

CREATE TABLE IF NOT EXISTS shipped_ledger (
    content_id     TEXT PRIMARY KEY,    -- stable id linking spec→script→voice→render→post
    topic          TEXT NOT NULL,
    topic_norm     TEXT NOT NULL,       -- normalized content-word string (dedup key)
    source_urls    TEXT,                -- JSON array of research/source URLs
    script_hash    TEXT,                -- hash of voiceover/narration text
    visual_hash    TEXT,                -- hash of the visual spec (diagram structure)
    voiceover_hash TEXT,                -- hash of the narration audio bytes
    template       TEXT,
    renderer       TEXT,
    status         TEXT NOT NULL DEFAULT 'generated',  -- generated|reviewed|posted|analysed
    posts          TEXT,                -- JSON: [{platform, url, posted_at}]
    engagement     TEXT,                -- JSON: per-platform engagement metrics
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_topic_norm ON shipped_ledger(topic_norm);
CREATE INDEX IF NOT EXISTS idx_ledger_status ON shipped_ledger(status);
CREATE INDEX IF NOT EXISTS idx_ledger_created ON shipped_ledger(created_at);
CREATE INDEX IF NOT EXISTS idx_ledger_script_hash ON shipped_ledger(script_hash);
CREATE INDEX IF NOT EXISTS idx_ledger_visual_hash ON shipped_ledger(visual_hash);
CREATE INDEX IF NOT EXISTS idx_ledger_voice_hash ON shipped_ledger(voiceover_hash);
"""


def now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def content_hash(title: str, url: str) -> str:
    return hashlib.sha256(f"{title}|{url}".encode("utf-8")).hexdigest()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def insert_items(niche: str, items: list[dict[str, Any]]) -> int:
    """Insert scraped items, skipping duplicates by content_hash. Returns new-row count."""
    inserted = 0
    with connect() as con:
        for it in items:
            h = content_hash(it["title"], it["url"])
            try:
                con.execute(
                    """INSERT INTO scraped_items
                       (niche, source, title, url, summary, published_at, content_hash, scraped_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        niche,
                        it["source"],
                        it["title"],
                        it["url"],
                        it.get("summary"),
                        it.get("published_at"),
                        h,
                        now(),
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass  # duplicate content_hash
    return inserted


def unscored(niche: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
    with connect() as con:
        if niche:
            return con.execute(
                "SELECT * FROM scraped_items WHERE status='new' AND niche=? ORDER BY scraped_at DESC LIMIT ?",
                (niche, limit),
            ).fetchall()
        return con.execute(
            "SELECT * FROM scraped_items WHERE status='new' ORDER BY scraped_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


def rescorable(niche: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
    """Items eligible for (re)scoring: brand-new OR already-scored. Lets a fixed
    rubric (e.g. recency/magnitude) be re-applied to rows that were scored under
    an older rubric. 'scripted'/'shipped' rows are left alone."""
    with connect() as con:
        if niche:
            return con.execute(
                "SELECT * FROM scraped_items WHERE status IN ('new','scored') AND niche=? "
                "ORDER BY scraped_at DESC LIMIT ?",
                (niche, limit),
            ).fetchall()
        return con.execute(
            "SELECT * FROM scraped_items WHERE status IN ('new','scored') "
            "ORDER BY scraped_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


def save_score(item_id: int, score: float, reason: str) -> None:
    with connect() as con:
        con.execute(
            "UPDATE scraped_items SET score=?, score_reason=?, scored_at=?, status='scored' WHERE id=?",
            (score, reason, now(), item_id),
        )


# ── RECENCY-WEIGHTED RANKING (2026-06-11) ──────────────────────────────────
# Regression: top_items()/top_unscripted_items() sorted purely ORDER BY score
# DESC, so 7-week-old score-95 seeds (incl. our own April marketing rows)
# outranked today's fresh news — the scheduler kept producing/posting stale
# topics. Fix: rank by an effective score = raw_score x 0.5^(age_days/half_life)
# so a big story decays out of the top over days. Half-life via
# CONTENTOPS_RANK_HALFLIFE_DAYS (default 5d): a 5-day-old item keeps half its
# weight, 10-day a quarter, 7-week ~0.7%. Pool is fetched score-first then
# re-ranked in Python (cheap; per-niche pool is small).
def _age_days(row: sqlite3.Row) -> float:
    """Best-effort age in days from published_at (true story age) or scraped_at
    (when it entered the pipeline). Robust to missing/garbage timestamps —
    unknowns return 'very old' so they cannot win the top slots."""
    now_dt = datetime.now(timezone.utc)
    for key in ("published_at", "scraped_at"):
        try:
            raw = row[key]
        except (KeyError, IndexError):
            raw = None
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (now_dt - dt).total_seconds() / 86400.0
        # reject garbage: future-dated by >1d, or absurdly old (pre-2000)
        if age < -1.0 or dt.year < 2000:
            continue
        return max(0.0, age)
    return 9999.0


def _rank_halflife_days() -> float:
    try:
        return float(os.environ.get("CONTENTOPS_RANK_HALFLIFE_DAYS", "5"))
    except (TypeError, ValueError):
        return 5.0


def _effective_score(row: sqlite3.Row, half_life_days: float) -> float:
    """Recency-decayed score used for ranking (raw score x 0.5^(age/half_life))."""
    try:
        base = float(row["score"] or 0.0)
    except (TypeError, ValueError):
        base = 0.0
    return base * (0.5 ** (_age_days(row) / max(0.1, half_life_days)))


def top_items(niche: str, limit: int = 5, min_score: float = 70.0) -> list[sqlite3.Row]:
    """Top items in 'scored'/'scripted' state, recency-decayed so fresh stories
    outrank weeks-old high-score seeds (see _effective_score). Same signature as
    before; ordering is now effective-score, not raw score."""
    hl = _rank_halflife_days()
    with connect() as con:
        pool = con.execute(
            """SELECT * FROM scraped_items
               WHERE niche=? AND score IS NOT NULL AND score >= ?
                 AND status IN ('scored','scripted')
               ORDER BY score DESC LIMIT 2000""",
            (niche, min_score),
        ).fetchall()
    pool.sort(key=lambda r: _effective_score(r, hl), reverse=True)
    return pool[:limit]


def top_unscripted_items(niche: str, limit: int = 5, min_score: float = 60.0) -> list[sqlite3.Row]:
    """Top items not yet scripted (status='scored'), recency-decayed.

    Used by `scripts.generate_for_niche`. Returns status='scored' only — the
    previous combined-status query returned high-score items as already-scripted
    duplicates which got filtered out in Python, producing scripts=0 cycles.
    Ordering is now effective-score (recency x score), not raw score, so fresh
    news is scripted before stale seeds."""
    hl = _rank_halflife_days()
    with connect() as con:
        pool = con.execute(
            """SELECT * FROM scraped_items
               WHERE niche=? AND score IS NOT NULL AND score >= ?
                 AND status='scored'
               ORDER BY score DESC LIMIT 2000""",
            (niche, min_score),
        ).fetchall()
    pool.sort(key=lambda r: _effective_score(r, hl), reverse=True)
    return pool[:limit]


def save_script(
    item_id: int,
    platform: str,
    duration_sec: int,
    hook: str,
    body: str,
    cta: str,
    hashtags: list[str],
    caption: str,
) -> int:
    with connect() as con:
        cur = con.execute(
            """INSERT INTO scripts
               (item_id, platform, duration_sec, hook, body, cta, hashtags, caption, generated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item_id,
                platform,
                duration_sec,
                hook,
                body,
                cta,
                json.dumps(hashtags),
                caption,
                now(),
            ),
        )
        con.execute("UPDATE scraped_items SET status='scripted' WHERE id=?", (item_id,))
        return cur.lastrowid or 0


def get_item(item_id: int) -> sqlite3.Row | None:
    """Fetch one scraped item by its primary-key id (per-item production lookup)."""
    with connect() as con:
        return con.execute(
            "SELECT * FROM scraped_items WHERE id=?", (item_id,)
        ).fetchone()


def list_items(niche: str | None = None, limit: int = 20) -> list[sqlite3.Row]:
    with connect() as con:
        if niche:
            return con.execute(
                "SELECT * FROM scraped_items WHERE niche=? ORDER BY scraped_at DESC LIMIT ?",
                (niche, limit),
            ).fetchall()
        return con.execute(
            "SELECT * FROM scraped_items ORDER BY scraped_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


def list_scripts(limit: int = 20) -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute(
            """SELECT s.*, i.title AS item_title, i.niche, i.url
               FROM scripts s JOIN scraped_items i ON i.id = s.item_id
               ORDER BY s.generated_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
