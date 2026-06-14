"""EventBus + Agent ABC + JSONL audit log for the connected pipeline.

This is the spine that lets the typed events in events.py actually move
between agents. Each agent registers which event types it listens for; the
bus dispatches in order. Every event is appended to
data/pipeline_runs/<correlation_id>/events.jsonl so any video can be
replayed from any stage without re-running upstream work.

Design choices locked here (operator-ratified or default-justified):
  • Synchronous dispatch by default — Python asyncio is reserved for
    AssetSourcer where parallel renderers (wan2gp/ltx/pexels) actually
    benefit. Most stages are fast enough that adding async overhead per
    event hurts more than it helps.
  • One-handler-per-event-type per agent. If an agent needs to react to
    multiple event types, it implements separate handler methods.
  • Handlers may return zero, one, or many events. The bus enqueues every
    returned event and processes the queue FIFO until empty.
  • Failures in one handler don't kill the whole run. The bus catches,
    logs to events.jsonl with event_type="HandlerError", and continues
    with the rest of the queue. This matches the operator's preference
    "exhaust alternatives before reporting blockers."
  • A retry-loop guard caps the queue at MAX_EVENTS_PER_RUN to prevent
    cycles (e.g. RelevanceGate ↔ AssetSourcer infinite ping-pong if
    score_beat() pathologically returns scores around the threshold).
"""
from __future__ import annotations

import json
import logging
import time
import traceback
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from pathlib import Path
from typing import Iterable

from .events import PipelineEvent, EVENT_TYPES

log = logging.getLogger("contentops.agents.bus")

ROOT = Path(__file__).resolve().parents[2]  # contentops-core/
RUNS_DIR = ROOT / "data" / "pipeline_runs"
MAX_EVENTS_PER_RUN = 200  # cycle guard


# ─── Agent ABC ──────────────────────────────────────────────────────────────

class Agent(ABC):
    """Subscribe to one or more event types; emit zero or more events back.

    Subclasses declare:
      name           — short identifier shown in events.jsonl emitter field
      listen_for()   — list of PipelineEvent subclasses this agent handles
      handle(event)  — called once per matching event; returns events to publish

    Handlers are NOT given the bus as a parameter — they return events to
    enqueue. This keeps agents pure-ish and easy to unit-test.
    """
    name: str = "unnamed"

    @abstractmethod
    def listen_for(self) -> list[type[PipelineEvent]]:
        """Return event classes this agent reacts to."""
        ...

    @abstractmethod
    def handle(self, event: PipelineEvent) -> Iterable[PipelineEvent]:
        """Process one event. Return iterable of events to publish next."""
        ...


# ─── EventBus ───────────────────────────────────────────────────────────────

class EventBus:
    """Synchronous in-process pub/sub with JSONL persistence per correlation_id.

    Usage:
        bus = EventBus()
        bus.subscribe(Researcher())
        bus.subscribe(ScenarioWriter())
        ...
        bus.publish(NewsItemSelected(...))   # primes the pump
        bus.run_until_idle()                  # drain queue until empty or capped
    """

    def __init__(self) -> None:
        self._handlers: dict[type[PipelineEvent], list[Agent]] = defaultdict(list)
        self._queue: deque[PipelineEvent] = deque()
        self._processed_count: int = 0
        self._jsonl_paths: dict[str, Path] = {}  # correlation_id → events.jsonl

    # ── subscription ──

    def subscribe(self, agent: Agent) -> None:
        for event_cls in agent.listen_for():
            self._handlers[event_cls].append(agent)
            log.debug(f"  {agent.name} subscribed to {event_cls.__name__}")

    # ── publishing ──

    def publish(self, event: PipelineEvent) -> None:
        """Add an event to the dispatch queue + persist to JSONL."""
        self._persist(event)
        self._queue.append(event)

    def run_until_idle(self) -> int:
        """Dispatch every queued event in FIFO order. Returns total events processed.

        Stops when queue is empty OR MAX_EVENTS_PER_RUN reached (cycle guard).
        """
        while self._queue and self._processed_count < MAX_EVENTS_PER_RUN:
            event = self._queue.popleft()
            self._dispatch_one(event)
            self._processed_count += 1

        if self._processed_count >= MAX_EVENTS_PER_RUN:
            log.error(f"Bus halted: hit MAX_EVENTS_PER_RUN={MAX_EVENTS_PER_RUN} — "
                      "likely a retry cycle. Inspect events.jsonl for the loop.")

        return self._processed_count

    # ── dispatch ──

    def _dispatch_one(self, event: PipelineEvent) -> None:
        handlers = self._handlers.get(type(event), [])
        if not handlers:
            log.debug(f"  no handlers for {type(event).__name__}")
            return

        for agent in handlers:
            t0 = time.time()
            try:
                results = list(agent.handle(event))
            except Exception as ex:
                self._persist_handler_error(event, agent, ex)
                log.exception(f"  {agent.name} crashed on {type(event).__name__}: {ex}")
                continue

            dt = time.time() - t0
            log.info(f"  {agent.name}({type(event).__name__}) → {len(results)} events  "
                     f"[{dt*1000:.0f}ms]")

            for new_event in results:
                self.publish(new_event)

    # ── persistence ──

    def _events_path(self, correlation_id: str) -> Path:
        if correlation_id not in self._jsonl_paths:
            run_dir = RUNS_DIR / correlation_id
            run_dir.mkdir(parents=True, exist_ok=True)
            self._jsonl_paths[correlation_id] = run_dir / "events.jsonl"
        return self._jsonl_paths[correlation_id]

    def _persist(self, event: PipelineEvent) -> None:
        path = self._events_path(event.correlation_id)
        with path.open("a", encoding="utf-8") as f:
            f.write(event.model_dump_json() + "\n")

    def _persist_handler_error(self, event: PipelineEvent, agent: Agent,
                                ex: Exception) -> None:
        """Append a synthetic HandlerError record to events.jsonl. Not a typed
        event class because we don't want handlers to react to handler errors —
        that's a debugging concern."""
        path = self._events_path(event.correlation_id)
        rec = {
            "event_type": "HandlerError",
            "correlation_id": event.correlation_id,
            "script_id": event.script_id,
            "timestamp": time.time(),
            "emitter": "bus",
            "failed_agent": agent.name,
            "failed_on_event": type(event).__name__,
            "failed_on_event_id": event.event_id,
            "exc_type": type(ex).__name__,
            "exc_message": str(ex),
            "traceback": traceback.format_exc(limit=10),
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    # ── replay ──

    @staticmethod
    def replay(correlation_id: str) -> list[PipelineEvent]:
        """Load the events.jsonl for a past run and reconstruct typed events.
        Skips HandlerError records (those aren't replayable as typed events)."""
        path = RUNS_DIR / correlation_id / "events.jsonl"
        if not path.exists():
            return []
        out: list[PipelineEvent] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            d = json.loads(line)
            if d.get("event_type") in EVENT_TYPES:
                out.append(EVENT_TYPES[d["event_type"]].model_validate(d))
        return out


# ─── Convenience: a tiny self-test that confirms the wiring ────────────────

if __name__ == "__main__":
    """Smoke test — run as: python -m contentops.agents.bus"""
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from .events import (
        AssetsReady, Beat, RelevanceGatePass, BeatRequiresRetry,
    )
    from . import relevance

    class FakeRelevanceAgent(Agent):
        """Wraps the relevance.evaluate() function as an Agent."""
        name = "relevance_gate"

        def listen_for(self):
            return [AssetsReady]

        def handle(self, event):
            return relevance.evaluate(event)

    bus = EventBus()
    bus.subscribe(FakeRelevanceAgent())

    # Prime with a synthetic AssetsReady
    test_beat = Beat(
        id="beat_01", index=0,
        voiceover="Grubhub uses four encrypted tokens.",
        t_start=0, t_end=4,
        scene_type="evidence",
        asset_path="/tmp/x.mp4",
        asset_caption="generic laptop close-up",
        asset_strategy="pexels",
    )
    bus.publish(AssetsReady(
        correlation_id="smoketest-001",
        script_id=999,
        emitter="test",
        beats=[test_beat],
    ))
    n = bus.run_until_idle()
    print(f"\nProcessed {n} events. Replay:")
    for ev in EventBus.replay("smoketest-001"):
        print(f"  {ev.timestamp:.0f}  {type(ev).__name__:25s}  emitter={ev.emitter}")
