"""Tests for shipped-ledger dedup wired into agentic topic selection (plan.py).

Standalone:  python tests/test_plan_dedup.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.gettempdir()) / "contentops_plan_dedup_test.db"
os.environ["CONTENTOPS_DB_PATH"] = str(_TMP_DB)
if _TMP_DB.exists():
    _TMP_DB.unlink()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import db, ledger as L  # noqa: E402
from contentops.agentic import plan  # noqa: E402

# Long enough to pass the anti-hallucination "needs a real body" filter.
_GOOD_SUMMARY = ("A detailed, grounded article body with well over eighty characters "
                 "of real content so the unverifiable filter accepts the item cleanly.")


def _wipe() -> None:
    with db.connect() as con:
        con.execute("DELETE FROM shipped_ledger")


def _item(title: str) -> dict:
    return {"title": title, "url": "https://example.com/a",
            "summary": _GOOD_SUMMARY, "niche": "ai"}


def test_picks_fresh_skips_near_dup():
    _wipe()
    L.record_generated("c1", "Quantum Flux Capacitors in Production")
    state = {"viral_top_5": [
        _item("Quantum Flux Capacitors Explained"),   # near-dup -> skipped
        _item("Sourdough Bread Hydration Ratios"),    # fresh    -> chosen
    ]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "Sourdough Bread Hydration Ratios", title


def test_all_duplicate_returns_none():
    _wipe()
    L.record_generated("c1", "Sourdough Bread Hydration Ratios")
    state = {"viral_top_5": [_item("sourdough bread hydration ratios")]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title is None, title


def test_fresh_when_ledger_empty():
    _wipe()
    state = {"viral_top_5": [_item("A Totally Novel Topic About Emperor Penguins")]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "A Totally Novel Topic About Emperor Penguins", title


def test_noop_when_no_fresh_topic():
    _wipe()
    L.record_generated("c1", "Sourdough Bread Hydration Ratios")
    state = {"viral_top_5": [_item("Sourdough Bread Hydration Ratios")]}
    action = plan.plan_next_action(state)
    assert action["type"] == "noop", action


def test_action_carries_source_url():
    _wipe()
    state = {"viral_top_5": [{
        "title": "Novel Emperor Penguin Migration Study 2026",
        "url": "https://example.com/penguins",
        "summary": _GOOD_SUMMARY, "niche": "ai", "id": "vq1",
    }]}
    action = plan.plan_next_action(state)
    assert action["type"] == "make_animated_infographic", action
    assert action.get("source_urls") == ["https://example.com/penguins"], action


def _run() -> int:
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
