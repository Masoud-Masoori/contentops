"""Motion Diagram daily-mix -- the autonomous job that builds the daily 3-pack.

Once per day:
  1. Walk data/viral_queue/*.json -- the items scrapers already populated.
  2. Classify each item into news / education / security via
     motion_diagram_router.classify_lane().
  3. Pick the top-scoring item per lane (3 items total).
  4. For each, render a motion-diagram video via motion_diagram_pipeline.
  5. Move every produced render into the approval queue at
     data/motion_diagram_approval_queue/<render_id>/ with a manifest.json
     the operator (or dashboard) reads to approve/reject.
  6. Mark consumed viral-queue items as processed so the next run picks
     fresh ones.

Approval is REQUIRED before publish per CLAUDE.md house rules
("Post from viral-queue auto: orange approve"). This module never calls
the social publishers; it only stages renders for review.

CLI:
  python -m contentops.motion_diagram_daily run        # full daily pass
  python -m contentops.motion_diagram_daily dry-run    # classify only
  python -m contentops.motion_diagram_daily status     # show queue depth

Scheduled by contentops.scheduler at 06:00 America/Toronto (operator's
preferred review-with-coffee window).
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .motion_diagram_router import (
    classify_lane,
    pick_daily_mix,
    rank_candidates,
    VALID_LANES,
)

log = logging.getLogger("contentops.motion_diagram_daily")

ROOT = Path(__file__).resolve().parents[1]
VIRAL_QUEUE_DIR = ROOT / "data" / "viral_queue"
APPROVAL_QUEUE_DIR = ROOT / "data" / "motion_diagram_approval_queue"
CONSUMED_DIR = VIRAL_QUEUE_DIR / "_consumed_by_motion_diagram"
DAILY_LOG = ROOT / "data" / "motion_diagram_daily_log.jsonl"

for _d in (APPROVAL_QUEUE_DIR, CONSUMED_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _load_viral_queue() -> list[dict[str, Any]]:
    """Read every JSON in viral_queue/ (excluding the _consumed subdir)."""
    items: list[dict[str, Any]] = []
    if not VIRAL_QUEUE_DIR.exists():
        return items
    for p in VIRAL_QUEUE_DIR.glob("*.json"):
        try:
            blob = json.loads(p.read_text(encoding="utf-8"))
            blob["_path"] = str(p)
            items.append(blob)
        except Exception as ex:
            log.warning(f"could not parse {p.name}: {ex}")
    log.info(f"viral queue: {len(items)} items")
    return items


def _stage_for_approval(render_result: dict[str, Any], item: dict[str, Any],
                        *, source: str | None = None) -> Path:
    """Move a rendered motion-diagram into the approval queue with manifest.

    source: optional provenance tag (e.g. "manual_burst") written to the
    manifest so a burst's auto-approve can target only its own renders (rule #8)."""
    render_id = render_result.get("render_id", "unknown")
    src_dir = Path(render_result.get("out_dir", ""))
    if not src_dir.exists():
        raise RuntimeError(f"render out_dir does not exist: {src_dir}")

    dst_dir = APPROVAL_QUEUE_DIR / render_id
    if dst_dir.exists():
        # Already staged (rerun); skip
        return dst_dir

    shutil.copytree(src_dir, dst_dir)

    manifest = {
        "render_id": render_id,
        "lane": render_result.get("lane"),
        "topic": render_result.get("topic"),
        "elapsed_s": render_result.get("elapsed_s"),
        "source_item": {
            "title": item.get("title"),
            "url": item.get("url"),
            "source": item.get("source"),
            "viral_score": item.get("score"),
            "lane_scores": item.get("_lane_scores"),
        },
        "outputs": {
            "final_mp4": render_result.get("final_mp4"),
            "gif": (render_result.get("exports") or {}).get("gif"),
            "linkedin_4x5": (render_result.get("exports") or {}).get("linkedin_4x5"),
            "carousel_count": len((render_result.get("exports") or {}).get("carousel") or []),
        },
        "qa": render_result.get("qa") or {},
        "status": "pending_approval",
        "staged_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
    }
    (dst_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info(f"staged for approval: {dst_dir}")
    return dst_dir


def _mark_consumed(item: dict[str, Any]) -> None:
    """Move the viral_queue JSON into _consumed_by_motion_diagram/ so the
    next daily pass picks fresh items."""
    src = Path(item.get("_path", ""))
    if not src.exists():
        return
    dst = CONSUMED_DIR / src.name
    try:
        src.rename(dst)
    except Exception as ex:
        log.warning(f"could not mark {src.name} consumed: {ex}")


def _append_daily_log(summary: dict[str, Any]) -> None:
    DAILY_LOG.parent.mkdir(parents=True, exist_ok=True)
    with DAILY_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")


def _render_diagram_lane(item: dict[str, Any]) -> dict[str, Any]:
    """Render education/security lanes via the ANIMATED CONCEPT EXPLAINER pipeline
    (Opus diagram spec + dagre layout + SisterProject voice). Subprocess to
    scripts/make_diagram_video.py. Returns a result shaped for _stage_for_approval.

    Replaces growing_diagram_pipeline (operator rated 0/10 for actual concept
    explainers like RAG — random stock b-roll on a concept the LLM never visualised).
    """
    import re as _re
    import subprocess as _sp

    topic = item.get("title") or "(untitled)"
    slug = _re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:80] or "diagram"
    out_dir = ROOT / "outputs" / "diagrams" / slug
    cmd = [sys.executable, str(ROOT / "scripts" / "make_diagram_video.py"), "--topic", topic]
    try:
        proc = _sp.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1800)
    except Exception as ex:
        return {"lane": "diagram", "topic": topic, "error": f"{type(ex).__name__}: {ex}"}

    final_mp4 = out_dir / "final.mp4"
    if proc.returncode != 0 or not final_mp4.exists():
        return {
            "lane": "diagram", "topic": topic,
            "error": (proc.stderr or proc.stdout or "")[-500:] or f"rc={proc.returncode}",
        }

    return {
        "lane": "diagram",
        "topic": topic,
        "render_id": slug,
        "out_dir": str(out_dir),
        "final_mp4": str(final_mp4),
        "spec": str(out_dir / "spec.json") if (out_dir / "spec.json").exists() else None,
    }


def _render_news_lane(item: dict[str, Any]) -> dict[str, Any]:
    """Render the NEWS lane via the hybrid NewsRecapVideo pipeline (real-visual
    Ken-Burns beats + recap card), NOT the abstract growing diagram. Runs the
    proven scripts/make_news_video.py as a subprocess and adapts its payload to
    the result shape _stage_for_approval expects. Never posts."""
    import re as _re
    import subprocess as _sp

    topic = item.get("title") or "(untitled)"
    url = item.get("url") or None
    slug = _re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:80] or "news"
    out_dir = ROOT / "outputs" / "news" / slug
    cmd = [sys.executable, str(ROOT / "scripts" / "make_news_video.py"), "--topic", topic]
    if url:
        cmd += ["--source-url", url]
    try:
        proc = _sp.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1800)
    except Exception as ex:
        return {"lane": "news", "topic": topic, "error": f"{type(ex).__name__}: {ex}"}

    payload_path = out_dir / "post_payload.json"
    if proc.returncode != 0 or not payload_path.exists():
        return {"lane": "news", "topic": topic,
                "error": (proc.stderr or proc.stdout or "")[-500:] or f"rc={proc.returncode}"}
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except Exception as ex:
        return {"lane": "news", "topic": topic, "error": f"payload unreadable: {ex}"}

    return {
        "lane": "news",
        "topic": topic,
        "render_id": slug,
        "out_dir": str(out_dir),
        "final_mp4": payload.get("final_mp4"),
        "qa": payload.get("qa") or {},
        "exports": {"gif": payload.get("preview_gif")},
        "status": payload.get("status"),
        "elapsed_s": payload.get("duration_seconds"),
    }


def run_daily_mix(*, dry_run: bool = False,
                  max_per_lane: int = 1,
                  lane_counts: dict[str, int] | None = None,
                  source: str | None = None) -> dict[str, Any]:
    """Pick top items per lane, render each, stage for approval.

    dry_run=True: classify + pick + write a plan to disk; do NOT render.
                   Useful for tuning the keyword router.
    max_per_lane:  default 1 (the "1 news + 1 education + 1 security" mix).
                   Bump to 2 for double-density days.
    lane_counts:   PER-LANE override, e.g. {"education": 2, "news": 1, "security": 0}.
                   Plan-selection ONLY — render functions are untouched. Lanes
                   absent from the dict (or 0) render nothing. Takes precedence
                   over max_per_lane. Used by manual_burst for operator bursts.
    source:        tag written into each staged manifest (e.g. "manual_burst")
                   so the approval gate can scope auto-approve to this run's
                   renders only (rule #8). None = leave manifest untagged.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.time()
    items = _load_viral_queue()

    # NEWS freshness: the scraped viral_queue can go stale (cron lag / scraper gap),
    # but the news lane must stay "as updated as possible". Pull live-fresh RSS
    # headlines (lane_hint='news', real published_at) and prepend them so the
    # age-ascending news sort in rank_candidates() floats them above stale seeds.
    # Best-effort: a network blip or missing feedparser yields [] and we fall back
    # to the queue (logged, never fatal). Only the news lane is affected — the hint
    # keeps these out of the education/security buckets.
    try:
        from contentops.news_video import fetch_fresh_news_candidates
        fresh = fetch_fresh_news_candidates(limit=12) or []
        if fresh:
            items = fresh + items
            log.info(f"news freshness: +{len(fresh)} live RSS candidates prepended "
                     f"(freshest: {(fresh[0].get('title') or '')[:70]!r})")
    except Exception as ex:
        log.warning(f"news freshness fetch skipped ({type(ex).__name__}: {ex})")

    if lane_counts is not None:
        # Operator-specified per-lane counts. Build the plan from ranked buckets
        # so each lane can take a different depth; 0/absent → empty lane.
        buckets = rank_candidates(items)
        plan = {lane: buckets[lane][:max(0, int(lane_counts.get(lane, 0)))]
                for lane in VALID_LANES}
    elif max_per_lane == 1:
        picks_by_lane = pick_daily_mix(items)
        plan = {lane: ([picks_by_lane[lane]] if picks_by_lane[lane] else [])
                for lane in VALID_LANES}
    else:
        buckets = rank_candidates(items)
        plan = {lane: buckets[lane][:max_per_lane] for lane in VALID_LANES}

    summary: dict[str, Any] = {
        "started_at": started_at,
        "dry_run": dry_run,
        "viral_queue_size": len(items),
        "plan": {lane: [{"item_id": it.get("item_id"),
                          "title": (it.get("title") or "")[:90],
                          "score": it.get("score"),
                          "url": it.get("url")}
                         for it in plan[lane]]
                 for lane in plan},
        "renders": [],
        "errors": [],
    }

    if dry_run:
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        summary["elapsed_s"] = round(time.time() - t0, 1)
        _append_daily_log(summary)
        return summary

    # 2026-05-30 (cleanup): killed the last link to growing_diagram_pipeline. Both
    # remaining lanes (news / education+security) now route to the two pipelines
    # the operator validated this session:
    #   news               -> NewsRecapVideo  via scripts/make_news_video.py
    #   education/security -> DiagramExplainer via scripts/make_diagram_video.py
    # The old growing_diagram path rendered abstract node-graphs the operator rated
    # 0/10 for actual concept explainers (e.g. RAG); see diagram_engine.py for the
    # replacement: dagre layout + Opus-tier spec + beat-driven reveals.
    for lane, candidates in plan.items():
        for item in candidates:
            try:
                log.info(f"[{lane}] rendering: {(item.get('title') or '')[:80]}")
                if lane == "news":
                    result = _render_news_lane(item)
                else:
                    result = _render_diagram_lane(item)
                if result.get("final_mp4") and Path(result["final_mp4"]).exists():
                    staged = _stage_for_approval(result, item, source=source)
                    summary["renders"].append({
                        "lane": lane,
                        "render_id": result.get("render_id"),
                        "staged_dir": str(staged),
                        "qa_decision": (result.get("qa") or {}).get("decision"),
                    })
                    _mark_consumed(item)
                else:
                    summary["errors"].append(
                        f"[{lane}] render produced no final_mp4 for item "
                        f"{item.get('item_id')}: {result.get('elapsed_s')}s elapsed"
                    )
            except Exception as ex:
                summary["errors"].append(
                    f"[{lane}] {type(ex).__name__}: {ex}"
                )
                log.exception(f"[{lane}] render failed")

    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    summary["elapsed_s"] = round(time.time() - t0, 1)
    _append_daily_log(summary)
    log.info(f"daily-mix done in {summary['elapsed_s']}s: "
             f"{len(summary['renders'])} rendered, "
             f"{len(summary['errors'])} errors")
    return summary


def inject_topic(lane: str, topic: str, *, score: float = 95.0,
                  source: str = "manual",
                  url: str | None = None) -> Path:
    """Write a synthetic viral_queue entry so daily-mix renders this topic next.

    Use when the auto-scraped content is event-news (not diagrammable) and you
    want to feed a curated topic from a LinkedIn creator / newsletter /
    handwritten brief. The next `run_daily_mix` call picks it up.

    Returns the path to the written viral_queue file.
    """
    import uuid as _uuid
    if lane not in VALID_LANES:
        raise ValueError(f"lane must be one of {VALID_LANES}; got {lane!r}")
    item_id = f"manual_{_uuid.uuid4().hex[:8]}"
    payload = {
        "niche": lane,
        "item_id": item_id,
        "score": score,
        "title": topic,
        "url": url or "",
        "source": source,
        "summary": "",
        "queued_at": datetime.now(timezone.utc).isoformat(),
        "manual_injection": True,
        # Bypass suitability filter for manual topics -- the operator vouches
        "_suitability_override": True,
    }
    qpath = VIRAL_QUEUE_DIR / f"{lane}_{item_id}.json"
    qpath.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(f"injected: {qpath}")
    return qpath


def status() -> dict[str, Any]:
    """Snapshot of the approval queue + recent daily-run telemetry."""
    pending = []
    if APPROVAL_QUEUE_DIR.exists():
        for d in sorted(APPROVAL_QUEUE_DIR.iterdir()):
            if not d.is_dir():
                continue
            manifest_path = d / "manifest.json"
            if not manifest_path.exists():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                pending.append({
                    "render_id": manifest.get("render_id"),
                    "lane": manifest.get("lane"),
                    "topic": (manifest.get("topic") or "")[:90],
                    "staged_at": manifest.get("staged_at"),
                    "qa_decision": (manifest.get("qa") or {}).get("decision"),
                    "status": manifest.get("status"),
                })
            except Exception:
                continue

    recent_runs: list[dict[str, Any]] = []
    if DAILY_LOG.exists():
        try:
            lines = DAILY_LOG.read_text(encoding="utf-8").strip().splitlines()
            for line in lines[-7:]:
                try:
                    recent_runs.append(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass

    return {
        "viral_queue_size": len(list(VIRAL_QUEUE_DIR.glob("*.json"))),
        "approval_queue_size": len(pending),
        "pending": pending,
        "recent_runs": recent_runs,
    }


def _main() -> int:
    # Force UTF-8 stdout/stderr — viral-queue titles routinely contain emoji
    # (⚡🔥🚀) and the default Windows cp1252 console crashes when printing the
    # JSON summary (UnicodeEncodeError). Same fix as the make_* scripts.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(level=logging.INFO,
                         format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="motion_diagram_daily",
                                  description="Daily motion-diagram mix (news/education/security)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="render today's mix and stage for approval")
    sub.add_parser("dry-run", help="classify viral queue + show plan; do not render")
    sub.add_parser("status", help="show approval-queue depth + recent runs")
    inj = sub.add_parser("inject", help="inject a manual topic (bypasses suitability) + render")
    inj.add_argument("--lane", required=True, choices=VALID_LANES)
    inj.add_argument("--topic", required=True, help="the topic / concept to diagram")
    inj.add_argument("--url", default=None, help="optional source URL")
    inj.add_argument("--no-render", action="store_true",
                      help="inject only; do not run pipeline (defer to next cron)")
    args = ap.parse_args()

    if args.cmd == "status":
        print(json.dumps(status(), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "inject":
        path = inject_topic(args.lane, args.topic, url=args.url, source="manual_cli")
        print(f"injected -> {path}")
        if args.no_render:
            return 0
        summary = run_daily_mix(dry_run=False, max_per_lane=1)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if not summary["errors"] else 1

    summary = run_daily_mix(dry_run=(args.cmd == "dry-run"))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
