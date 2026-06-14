"""Approval feedback loop — record rejections, scan for recurring patterns, file tickets.

Per CLAUDE.md (Your Brand 2026-04-22 update):
  "Rejections without feedback = wasted signal. With feedback, each reject makes the
   NEXT render better. The cycle converges faster than pure-review."

Schema for `data/rejections.jsonl` (one JSON object per line):
{
  "ts": "2026-04-28T14:32:00Z",
  "script_id": 27,
  "comment": "caption is too small to read on a phone",
  "category": "caption",          # auto-extracted
  "platform": "instagram",
  "artifact_refs": ["data/renders/script_27/final.mp4"],
  "deleted": true                  # whether artifacts were removed
}

Pattern detection:
  - Frequency-based: same category seen >=3 times in last 14 days → ticket
  - Recency-weighted: newer rejections count more (decay 0.9/day)
  - Output ticket file: ./\operator-bridge\\inbox.md (P2 line) + ticket JSON in
    data/feedback_tickets/<utc_iso>.json so the operator + Claude can read either.

When wired into the dashboard (POST /api/reject/{script_id}), every rejection
records here AND deletes the artifact (per CLAUDE.md "rejected artifacts are
deleted from disk" rule). Weekly APScheduler job runs scan_for_patterns().
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Iterable, Optional

ROOT = Path(__file__).resolve().parents[1]
REJECTIONS_LOG = ROOT / "data" / "rejections.jsonl"
TICKETS_DIR = ROOT / "data" / "feedback_tickets"
INBOX_PATH = Path(r"./operator-bridge\inbox.md")

log = logging.getLogger("contentops.feedback")

# ─── Categories: keyword → label ──────────────────────────────────────────────
# When the operator types a free-form comment, we extract a category by matching
# against this table. Multiple matches → multi-label rejection (each contributes
# to its own pattern bucket).
_CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "caption":    ["caption", "subtitle", "text overlay", "title size", "font"],
    "voice":      ["voice", "tts", "narration", "audio", "robotic", "monotone"],
    "music":      ["music", "soundtrack", "bgm", "score", "track"],
    "pacing":     ["pacing", "too fast", "too slow", "rushed", "drags"],
    "hook":       ["hook", "opening", "first second", "attention"],
    "cta":        ["cta", "call to action", "ending", "outro", "closer"],
    "visuals":    ["visual", "b-roll", "footage", "scene", "background", "stock"],
    "avatar":     ["avatar", "face", "lipsync", "lip sync", "talking head", "sisterproject"],
    "captions_position": ["caption position", "caption too low", "caption too high", "caption blocks"],
    "color":      ["color", "grade", "saturation", "tone", "white balance"],
    "brand":      ["brand", "voice", "off-brand", "doesn't sound like us", "tone wrong"],
    "factual":    ["wrong", "incorrect", "false", "factual", "fact", "lie"],
    "length":     ["too long", "too short", "duration", "length", "trim"],
}


def _classify_categories(comment: str) -> list[str]:
    """Return all category labels that match the comment (case-insensitive substring)."""
    if not comment:
        return ["unspecified"]
    blob = comment.lower()
    hits = [cat for cat, kws in _CATEGORY_KEYWORDS.items() if any(kw in blob for kw in kws)]
    return hits or ["unspecified"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ─── Public: record_rejection ─────────────────────────────────────────────────

def record_rejection(
    script_id: int,
    comment: str,
    *,
    artifact_refs: Optional[list[str | Path]] = None,
    platform: Optional[str] = None,
    delete_artifacts: bool = True,
) -> dict:
    """Append a rejection to data/rejections.jsonl. Returns the row dict.

    Args:
        script_id: id of the rejected script (matches scripts table id).
        comment: free-form rejection reason. NON-EMPTY required (per CLAUDE.md).
        artifact_refs: paths or path-strings to delete (final.mp4, narration.mp3, etc.)
                       If None, defaults to the entire data/renders/script_<id>/ tree.
        platform: x | instagram | linkedin | tiktok | youtube-studio | threads | bluesky.
        delete_artifacts: if True (default), removes the listed paths after recording.

    Raises:
        ValueError: if comment is empty/whitespace (per the house rule "every rejection
                    requires a comment").
    """
    if not (comment or "").strip():
        raise ValueError("rejection requires a non-empty comment "
                         "(per CLAUDE.md social-marketing house rule)")

    if artifact_refs is None:
        default_dir = ROOT / "data" / "renders" / f"script_{script_id}"
        artifact_refs = [default_dir] if default_dir.exists() else []

    refs_str = [str(Path(p).resolve()) for p in artifact_refs]
    row = {
        "ts": _now_iso(),
        "script_id": int(script_id),
        "comment": comment.strip(),
        "category": _classify_categories(comment),
        "platform": platform,
        "artifact_refs": refs_str,
        "deleted": False,
    }

    if delete_artifacts:
        for p_str in refs_str:
            p = Path(p_str)
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.is_file():
                    p.unlink()
                row["deleted"] = True
                log.info(f"deleted artifact: {p}")
            except Exception as ex:
                log.warning(f"could not delete {p}: {ex}")

    REJECTIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with REJECTIONS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    log.info(f"rejection recorded: script={script_id} categories={row['category']}")
    return row


# ─── Public: scan_for_patterns ────────────────────────────────────────────────

def _read_rejections(since: Optional[datetime] = None) -> list[dict]:
    if not REJECTIONS_LOG.exists():
        return []
    out = []
    cutoff_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ") if since else None
    with REJECTIONS_LOG.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if cutoff_iso and row.get("ts", "") < cutoff_iso:
                    continue
                out.append(row)
            except json.JSONDecodeError:
                continue
    return out


def _decay_weight(ts_iso: str, now: datetime, half_life_days: float = 7.0) -> float:
    """Newer rejections weigh more. half-life of 7 days = 0.5 weight at 7 days old."""
    try:
        ts = datetime.strptime(ts_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return 1.0
    age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
    return 0.5 ** (age_days / half_life_days)


def scan_for_patterns(
    *,
    window_days: int = 14,
    min_count: int = 3,
    min_weighted: float = 2.0,
) -> list[dict]:
    """Find recurring rejection categories. Returns ticket dicts ready to file.

    A category becomes a "pattern" (= a ticket) when EITHER:
      - count of rejections in the window >= min_count, OR
      - sum of recency-weighted scores >= min_weighted.

    Returns: [{category, count, weighted_score, exemplars[], suggested_fix}, ...]
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)
    rows = _read_rejections(since=since)
    if not rows:
        return []

    by_cat: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        cats = r.get("category") or ["unspecified"]
        if isinstance(cats, str):
            cats = [cats]
        for c in cats:
            by_cat[c].append(r)

    tickets = []
    for cat, items in by_cat.items():
        weighted = sum(_decay_weight(it.get("ts", ""), now) for it in items)
        if len(items) >= min_count or weighted >= min_weighted:
            exemplars = sorted(items, key=lambda x: x.get("ts", ""), reverse=True)[:3]
            tickets.append({
                "category": cat,
                "count": len(items),
                "weighted_score": round(weighted, 2),
                "window_days": window_days,
                "exemplars": [{"script_id": e["script_id"],
                               "ts": e["ts"],
                               "comment": e["comment"][:200]} for e in exemplars],
                "suggested_fix": _suggest_fix(cat, exemplars),
            })

    tickets.sort(key=lambda t: t["weighted_score"], reverse=True)
    return tickets


# ─── Suggested-fix templates per category ─────────────────────────────────────

def _suggest_fix(category: str, exemplars: list[dict]) -> str:
    """Generate a one-line suggestion the operator (or Claude) can act on."""
    suggestions = {
        "caption":   "Tune CAPTION_STYLE FontSize / MarginV in video_render.py:204",
        "voice":     "Switch TTS engine or tune voice-direction prosody (intonation tuning)",
        "music":     "Drop a different track in data/assets/music/ or adjust energy filter",
        "pacing":    "Adjust beat target_dur in plan_beats() or _WAN_SCENE_SYSTEM camera speeds",
        "hook":      "Set CONTENTOPS_HOOK_ACCEL=1.20 or rewrite hook formula in hooks.py",
        "cta":       "Strengthen cta_directive in scripts.py — should drive comment / share",
        "visuals":   "Improve beat-level ltx_prompt template or expand entity_cast registry",
        "avatar":    "Re-shoot photo at higher resolution OR upgrade lipsync engine to Hallo2",
        "color":     "Set edit_plan.color_grade and ensure ffmpeg eq filter applies it",
        "brand":     "Run brand-voice:brand-voice-enforcement on every draft before surfacing",
        "factual":   "Add fact-check step using Perplexity Sonar before publish (gate fix)",
        "length":    "Adjust duration_sec in scripts.generate_script() default",
        "captions_position": "Reduce MarginV in CAPTION_STYLE (currently 100 in 288px space = 667px from bottom)",
        "unspecified": "Add explicit category keywords next time — see contentops/feedback.py:_CATEGORY_KEYWORDS",
    }
    return suggestions.get(category, f"Investigate '{category}' rejections manually.")


# ─── Ticket persistence ───────────────────────────────────────────────────────

def write_tickets(tickets: list[dict]) -> Optional[Path]:
    """Persist tickets to data/feedback_tickets/<utc_iso>.json AND append a summary
    line to ./\operator-bridge\\inbox.md as a P2 item per CLAUDE.md.

    Returns the JSON path (or None if no tickets to write).
    """
    if not tickets:
        return None
    TICKETS_DIR.mkdir(parents=True, exist_ok=True)
    ts = _now_iso().replace(":", "-")
    json_path = TICKETS_DIR / f"{ts}.json"
    json_path.write_text(json.dumps({"generated_at": _now_iso(), "tickets": tickets},
                                    indent=2, ensure_ascii=False), encoding="utf-8")

    # Append a one-paragraph summary to the inbox so the operator sees it on next session
    if INBOX_PATH.exists() or INBOX_PATH.parent.exists():
        try:
            top3 = tickets[:3]
            summary = f"\n## P2 — ContentOps feedback patterns ({_now_iso()})\n\n"
            for t in top3:
                summary += (f"- **{t['category']}** ×{t['count']} (weighted {t['weighted_score']}): "
                            f"{t['suggested_fix']}\n")
            summary += f"\nFull tickets: `{json_path}`\n"
            with INBOX_PATH.open("a", encoding="utf-8") as f:
                f.write(summary)
            log.info(f"appended {len(top3)} top tickets to {INBOX_PATH}")
        except Exception as ex:
            log.warning(f"could not append to inbox.md: {ex}")
    return json_path


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _main() -> int:
    import argparse
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="ContentOps approval feedback CRUD + scan")
    sub = ap.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="Record a rejection")
    rec.add_argument("--script-id", type=int, required=True)
    rec.add_argument("--comment", required=True)
    rec.add_argument("--platform", default=None)
    rec.add_argument("--keep-artifacts", action="store_true",
                     help="Don't delete artifacts (debug-only)")

    scan = sub.add_parser("scan", help="Scan for recurring patterns and file tickets")
    scan.add_argument("--window-days", type=int, default=14)
    scan.add_argument("--min-count", type=int, default=3)
    scan.add_argument("--write", action="store_true", help="Persist tickets to disk + inbox.md")

    show = sub.add_parser("show", help="Print recent rejections")
    show.add_argument("--days", type=int, default=14)

    args = ap.parse_args()

    if args.cmd == "record":
        row = record_rejection(args.script_id, args.comment,
                               platform=args.platform,
                               delete_artifacts=not args.keep_artifacts)
        print(json.dumps(row, indent=2))
        return 0

    if args.cmd == "scan":
        tickets = scan_for_patterns(window_days=args.window_days, min_count=args.min_count)
        print(f"Found {len(tickets)} pattern(s):")
        for t in tickets:
            print(f"  - {t['category']}: {t['count']} rejections, weighted={t['weighted_score']}")
            print(f"    suggested: {t['suggested_fix']}")
        if args.write and tickets:
            path = write_tickets(tickets)
            print(f"\nWrote tickets to: {path}")
        return 0

    if args.cmd == "show":
        since = datetime.now(timezone.utc) - timedelta(days=args.days)
        rows = _read_rejections(since=since)
        print(f"Last {args.days} days: {len(rows)} rejection(s)")
        for r in rows:
            print(f"  [{r['ts']}] script={r['script_id']} cat={r['category']} "
                  f"comment={r['comment'][:80]}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
