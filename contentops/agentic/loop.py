"""LOOP — orchestrate the OODA cycle (Observe → Plan → Route → Execute → Evaluate → Remember).

Usage:
    from contentops.agentic import run_loop
    run_loop(max_cycles=3, dry_run=False)

CLI:
    python -m contentops.agentic.loop --max-cycles 3
    python -m contentops.agentic.loop --topic "Vector Databases" --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

# 2026-05-22 -- force UTF-8 stdout/stderr so emojis in topics (👇 🚀 🔥 etc)
# don't crash print() calls. Windows default cp1252 can't encode most emojis
# and the agentic process spawned by pythonw.exe + bat-redirect inherits
# cp1252 unless we reconfigure here. Idempotent — Python 3.7+ supports
# .reconfigure() on TextIOWrapper. If the streams are already UTF-8 this
# is a no-op.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, Exception):
    pass

from .observe import observe_state
from .plan import plan_next_action
from .route import select_route
from .execute import execute_action, stage_for_publisher, dispatch_via_publisher
from .evaluate import evaluate_artifact
from .memory import remember, recall_outcomes

ROOT = Path(__file__).resolve().parents[2]


def run_one_cycle(*, override_topic: str | None = None,
                  override_template: str | None = None,
                  dry_run: bool = False) -> dict[str, Any]:
    """Execute one OODA cycle. Returns the outcome record."""
    t0 = time.time()
    cycle_id = f"c{int(t0)}"

    print(f"\n==========================================================")
    print(f"  CYCLE {cycle_id}  (dry_run={dry_run})")
    print(f"==========================================================")

    # ── REFRESH (rule: "best pick always follows a fresh scrape") ────────────
    # observe_state() reads data/viral_queue/*.json AS-IS from disk and never
    # scrapes, so without this we could pick the best of a STALE queue. Scrape
    # every active niche first — freshness-guarded so rapid cycles don't hammer
    # sources. Scrape-only (never posts). Toggle off: CONTENTOPS_REFRESH_BEFORE_PICK=0.
    if os.environ.get("CONTENTOPS_REFRESH_BEFORE_PICK", "1").lower() not in ("0", "false", "no", "off"):
        try:
            from contentops import scheduler as _sched
            _r = _sched.refresh_all_niches()
            if _r.get("refreshed"):
                print(f"[REFRESH] scraped {len(_r.get('niches', []))} niche(s) before pick "
                      f"({len(_r.get('errors', []))} error(s))")
            else:
                print(f"[REFRESH] skipped — {_r.get('reason', 'queue fresh')}")
        except Exception as ex:
            print(f"[REFRESH] skipped ({type(ex).__name__}: {ex})")

    # ── OBSERVE ─────────────────────────────────────────────────────────────
    print("\n[OBSERVE] scanning world state...")
    state = observe_state()
    print(f"  viral_queue_size: {state['viral_queue_size']}")
    print(f"  platform_counts_24h: {state['platform_counts_24h']}")
    print(f"  rejection_patterns: {state['rejection_patterns']}")

    # ── PLAN ────────────────────────────────────────────────────────────────
    print("\n[PLAN] choosing next action...")
    action = plan_next_action(state,
                              override_topic=override_topic,
                              override_template=override_template)
    print(f"  type: {action.get('type')}")
    print(f"  topic: {action.get('topic')}")
    print(f"  template: {action.get('template')}")
    print(f"  voice: {action.get('voice')}")
    print(f"  rationale: {action.get('rationale', '')[:200]}")

    if action.get("type") == "noop":
        elapsed = time.time() - t0
        print(f"\n[NOOP] {action.get('rationale')}")
        return {"cycle_id": cycle_id, "action": action,
                "elapsed_s": elapsed, "noop": True}

    # ── ROUTE ───────────────────────────────────────────────────────────────
    print("\n[ROUTE] selecting tool chain...")
    route = select_route(action)
    print(f"  renderer: {(route.get('renderer') or {}).get('id')}")
    print(f"  tts:      {(route.get('tts') or {}).get('id')}")
    print(f"  llm:      {(route.get('llm') or {}).get('id')}")
    print(f"  cost:     {route.get('estimated_cost')}")
    print(f"  ETA:      ~{route.get('estimated_time_s')}s")

    if dry_run:
        print("\n[DRY-RUN] skipping execute + evaluate; stopping here.")
        return {"cycle_id": cycle_id, "action": action, "route": route,
                "dry_run": True, "elapsed_s": time.time() - t0}

    # ── EXECUTE ─────────────────────────────────────────────────────────────
    print("\n[EXECUTE] running the chosen pipeline...")
    exec_result = execute_action(action, route)
    print(f"  ok: {exec_result.get('ok')}")
    print(f"  elapsed: {exec_result.get('elapsed_s', 0):.1f}s")
    if not exec_result.get("ok"):
        print(f"  ERROR: {exec_result.get('error')}")
        print(f"  stderr_tail:\n{exec_result.get('stderr_tail', '')[:600]}")

    # ── EVALUATE ────────────────────────────────────────────────────────────
    print("\n[EVALUATE] scoring the artifact...")
    evaluation = evaluate_artifact(exec_result.get("artifacts", {}))
    print(f"  score:   {evaluation['score']:.2f}")
    print(f"  verdict: {evaluation['verdict'].upper()}")
    print(f"  checks:  {evaluation['n_passed']}/{evaluation['n_checks']}")
    for c in evaluation["checks"]:
        mark = "✓" if c["ok"] else "✗"
        try:
            print(f"    {mark} {c['name']}: {c['note']}")
        except UnicodeEncodeError:
            mark = "OK" if c["ok"] else "FAIL"
            print(f"    {mark} {c['name']}: {c['note']}")

    # ── STAGE (if verdict=ship) ─────────────────────────────────────────────
    queue_dir = None
    if evaluation.get("verdict") == "ship":
        try:
            queue_dir = stage_for_publisher(action, exec_result.get("artifacts", {}))
            if queue_dir:
                print(f"\n[STAGE] staged for publisher: {queue_dir.name}")
        except Exception as ex:
            print(f"\n[STAGE] failed: {type(ex).__name__}: {ex}")

    # ── REMEMBER ────────────────────────────────────────────────────────────
    elapsed = time.time() - t0
    remember(action, route, exec_result, evaluation, elapsed, cycle_id=cycle_id)
    print(f"\n[REMEMBER] cycle {cycle_id} logged to data/agentic/outcomes.jsonl")
    print(f"  Total cycle time: {elapsed:.1f}s")

    return {
        "cycle_id": cycle_id,
        "action": action,
        "route": route,
        "exec": exec_result,
        "evaluation": evaluation,
        "elapsed_s": elapsed,
    }


def run_loop(max_cycles: int = 1, *, dry_run: bool = False,
             override_topic: str | None = None,
             override_template: str | None = None,
             stagger_seconds: int = 30,
             dispatch_after: bool = False,
             dispatch_platforms: list[str] | None = None) -> list[dict[str, Any]]:
    """Run N cycles. Each cycle re-observes the world (so finished posts are
    seen as 'used'). Stagger so we don't pound F5-TTS / llama-server.

    2026-05-29 SAFETY (rule #8 "never post without approval"): dispatch_after now
    defaults to FALSE. The loop STAGES renders into the approval queue and stops —
    it never auto-posts. Publishing happens only after the operator approves a
    render (publish_now --approve <id> / dashboard), and even then nightly_publisher
    only posts manifest-approved items. Pass dispatch_after=True explicitly for an
    operator-triggered post-after-generate run.

    2026-05-25 — checks data/CONTENTOPS_PAUSED.json BEFORE starting any
    cycle. If operator paused the system (e.g. during a meeting), exits
    cleanly with no work done. Pause file auto-clears when its deadline
    passes, so the next cron tick resumes normally.
    """
    # 2026-05-27 — UNIFIED STATE CHECK. Single source of truth, honors
    # legacy CONTENTOPS_PAUSED.json. Three states: running / paused / stopped.
    # We check ONCE at loop entry — deliberately don't check between cycles
    # so a long meeting doesn't leave a cycle mid-render. Better to let the
    # in-flight cycle finish + check at the next scheduled tick.
    from contentops.app_state import should_run
    ok, reason = should_run()
    if not ok:
        print(f"[LOOP] NOT RUNNING — exiting cleanly")
        print(f"  reason: {reason}")
        print(f"[LOOP] no cycles will run this tick")
        return []
    outcomes = []
    for i in range(max_cycles):
        try:
            outcome = run_one_cycle(override_topic=override_topic if i == 0 else None,
                                    override_template=override_template if i == 0 else None,
                                    dry_run=dry_run)
            outcomes.append(outcome)
            # If verdict is "abandon" we stop the loop entirely (something's broken)
            ev = outcome.get("evaluation", {})
            if ev.get("verdict") == "abandon":
                print(f"\n[LOOP] verdict=abandon; stopping after cycle {i+1}")
                break
            # Stagger between cycles
            if i < max_cycles - 1 and stagger_seconds > 0 and not dry_run:
                print(f"\n[LOOP] stagger {stagger_seconds}s before next cycle...")
                time.sleep(stagger_seconds)
        except KeyboardInterrupt:
            print("\n[LOOP] interrupted by operator")
            break
        except Exception as ex:
            print(f"\n[LOOP] cycle {i+1} crashed: {type(ex).__name__}: {ex}")
            import traceback
            traceback.print_exc()
            break

    # ── DISPATCH (multi-platform fan-out) ─────────────────────────────────
    # We run the publisher MULTIPLE rounds — each round picks a different
    # platform per render (publisher's _platforms_already_used_for_render
    # check skips already-posted platforms). With 5 platforms supported,
    # fan_out_rounds=6 ensures we hit every eligible platform.
    n_shipped = sum(1 for o in outcomes
                    if (o.get("evaluation") or {}).get("verdict") == "ship")
    if dispatch_after and not dry_run and n_shipped > 0:
        print(f"\n==========================================================")
        print(f"  DISPATCH — fanning out {n_shipped} staged posts across all platforms")
        print(f"==========================================================")
        # 2026-05-21: added tiktok per operator brief — @sisterproject_ai has only 1
        # post and needs new content. TikTok is 🟠 in CLAUDE.md but operator
        # explicitly approved via "send all those to all my socials".
        plats = dispatch_platforms or ["x", "threads", "linkedin", "instagram", "youtube", "tiktok"]
        result = dispatch_via_publisher(
            platforms=plats,
            max_posts=n_shipped,        # each round posts up to N renders
            fan_out_rounds=len(plats) + 1,  # one round per platform + 1 buffer
        )
        print(f"  total posts attempted: {result.get('total_posts_attempted')}")
        print(f"  total elapsed: {result.get('elapsed_s', 0):.1f}s")
        for r in result.get("rounds", []):
            print(f"  round {r.get('round')}: posts={r.get('posts_attempted')}, "
                  f"rc={r.get('rc')}, {r.get('elapsed_s')}s")
    return outcomes


def main() -> int:
    ap = argparse.ArgumentParser(prog="contentops.agentic.loop")
    ap.add_argument("--max-cycles", type=int, default=1,
                    help="How many OODA cycles to run (default 1)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Plan + route only; don't execute or remember")
    ap.add_argument("--topic", default=None, help="Force a specific topic")
    ap.add_argument("--template", default=None, help="Force a specific template")
    ap.add_argument("--stagger-s", type=int, default=30,
                    help="Seconds between cycles when max-cycles>1")
    args = ap.parse_args()

    outcomes = run_loop(
        max_cycles=args.max_cycles,
        dry_run=args.dry_run,
        override_topic=args.topic,
        override_template=args.template,
        stagger_seconds=args.stagger_s,
    )
    print(f"\n==========================================================")
    print(f"  DONE — {len(outcomes)} cycles completed")
    print(f"==========================================================")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
