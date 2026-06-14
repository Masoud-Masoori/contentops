"""Entry point: `python -m contentops.agentic [run|plan|observe|catalog] ...`"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from contentops.agentic.observe import observe_state
from contentops.agentic.plan import plan_next_action
from contentops.agentic.route import select_route
from contentops.agentic.loop import run_loop
from contentops.agentic.catalog import REGISTRY


def main() -> int:
    ap = argparse.ArgumentParser(prog="contentops.agentic")
    sub = ap.add_subparsers(dest="cmd", required=True)

    rp = sub.add_parser("run", help="Run N OODA cycles")
    rp.add_argument("--max-cycles", type=int, default=1)
    rp.add_argument("--dry-run", action="store_true")
    rp.add_argument("--topic", default=None)
    rp.add_argument("--template", default=None)
    rp.add_argument("--stagger-s", type=int, default=30)
    # 2026-05-31: dispatch is OPT-IN (rule #8 "never post without approval").
    # Cron path (agentic_24x7.bat) renders + stages and STOPS. The dashboard's
    # explicit RUN-button + /api/run-pipeline pass --dispatch so an operator
    # click yields posts in the same cycle. Honors SOCIAL_KILL_SWITCH + per-
    # platform caps inside publish_now regardless. Pass --platforms a,b,c to
    # restrict the fan-out; default is the full set.
    rp.add_argument("--dispatch", action="store_true",
                    help="After cycles, fan-out the freshly-staged posts via publish_now")
    rp.add_argument("--platforms", default=None,
                    help="Comma-separated platform list for --dispatch (default: all)")

    sub.add_parser("observe", help="Print the current world state")
    pp = sub.add_parser("plan", help="Plan an action without running it")
    pp.add_argument("--topic", default=None)
    pp.add_argument("--template", default=None)
    sub.add_parser("catalog", help="List the skill/MCP/tool registry")

    args = ap.parse_args()

    if args.cmd == "observe":
        print(json.dumps(observe_state(), indent=2))
        return 0
    if args.cmd == "plan":
        state = observe_state()
        action = plan_next_action(state, override_topic=args.topic,
                                  override_template=args.template)
        print(json.dumps(action, indent=2))
        route = select_route(action) if action.get("type") != "noop" else {}
        if route:
            print("\nRoute:")
            print(json.dumps({
                "renderer_id": (route.get("renderer") or {}).get("id"),
                "tts_id": (route.get("tts") or {}).get("id"),
                "llm_id": (route.get("llm") or {}).get("id"),
                "fallbacks": route.get("fallbacks"),
                "estimated_cost": route.get("estimated_cost"),
                "estimated_time_s": route.get("estimated_time_s"),
            }, indent=2))
        return 0
    if args.cmd == "catalog":
        for entry in REGISTRY:
            print(f"  [{entry['kind']:>8}] tier={entry['quality_tier']} "
                  f"{entry['id']:<30} :: {', '.join(entry['capabilities'][:3])}...")
        return 0
    if args.cmd == "run":
        platforms = None
        if args.platforms:
            platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
        run_loop(
            max_cycles=args.max_cycles,
            dry_run=args.dry_run,
            override_topic=args.topic,
            override_template=args.template,
            stagger_seconds=args.stagger_s,
            dispatch_after=args.dispatch,
            dispatch_platforms=platforms,
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
