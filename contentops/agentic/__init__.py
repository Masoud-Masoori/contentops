"""ContentOps Agentic Brain.

Per operator brief 2026-05-21: ContentOps should be AGENTIC — not just a set of
scripts the operator runs. The platform observes inputs (viral queue, engagement,
operator feedback), plans the next action, routes to the best tool, executes,
evaluates output, stores outcomes, and repeats with learned weights.

Architecture (OODA loop + memory):
    observe.py  → scan inputs, surface candidates
    plan.py     → decide WHAT to create (topic / template / platform)
    route.py    → decide HOW to create it (which skill / MCP / pipeline)
    execute.py  → run the chosen pipeline
    evaluate.py → score the output (visual / audio / brand)
    memory.py   → persist outcomes, learn routing weights
    loop.py     → orchestrate one or N cycles
    catalog.py  → registry of available skills / MCPs / pipelines

CLI:
    python -m contentops.agentic run --max-cycles 3
    python -m contentops.agentic plan --topic "Vector Databases"
    python -m contentops.agentic catalog
"""
from .catalog import REGISTRY, get_capability_match
from .observe import observe_state
from .plan import plan_next_action
from .route import select_route
from .execute import execute_action
from .evaluate import evaluate_artifact
from .memory import remember, recall_outcomes
from .loop import run_loop

__all__ = [
    "REGISTRY", "get_capability_match",
    "observe_state", "plan_next_action", "select_route",
    "execute_action", "evaluate_artifact",
    "remember", "recall_outcomes", "run_loop",
]
