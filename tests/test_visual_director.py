"""Tests for visual_director — per-beat visual briefs + relevance scoring.
Standalone:  python tests/test_visual_director.py
LLM is monkeypatched (no network).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import visual_director as VD  # noqa: E402
import contentops.llm as llm  # noqa: E402

_BEATS = [
    {"narration": "OpenAI just launched GPT-5.5 with major reasoning gains."},
    {"narration": "It writes and debugs code far faster than GPT-5."},
    {"narration": "The model runs in giant cloud data centers."},
]


def _patch(fn):
    orig = llm.chat_json_reason
    llm.chat_json_reason = fn
    return orig


def test_brief_is_entity_driven_not_literal_topic():
    orig = _patch(lambda **k: {
        "entities": ["OpenAI", "GPT-5.5"],
        "beats": [
            {"query_terms": ["person coding on laptop", "ai chatbot screen"], "anchor": True},
            {"query_terms": ["software developer debugging", "code on monitor"]},
            {"query_terms": ["data center servers", "server room racks"]},
        ],
    })
    try:
        brief = VD.plan_beat_visuals("OpenAI launches GPT-5.5 with major reasoning gains", _BEATS)
    finally:
        llm.chat_json_reason = orig
    assert len(brief["beats"]) == 3
    # No beat query is the literal headline; all are concrete multi-word nouns.
    for b in brief["beats"]:
        assert b["query_terms"], "every beat needs query terms"
        for q in b["query_terms"]:
            assert "launches gpt-5.5" not in q.lower(), f"literal-topic query leaked: {q}"
            assert len(q.split()) >= 2, f"too-thin query: {q}"
    assert brief["beats"][0]["anchor"] is True


def test_brief_strips_generic_terms_and_backfills():
    orig = _patch(lambda **k: {"entities": [], "beats": [
        {"query_terms": ["technology", "business", "innovation"]},  # all generic -> stripped
        {"query_terms": []},                                         # empty -> backfilled
        {"query_terms": ["data center servers"]},
    ]})
    try:
        brief = VD.plan_beat_visuals("OpenAI launches GPT-5.5", _BEATS)
    finally:
        llm.chat_json_reason = orig
    # generic-only beat must be backfilled to real footage, not left empty
    assert brief["beats"][0]["query_terms"], "generic-only beat should backfill"
    assert all(q.lower() not in VD._GENERIC for q in brief["beats"][0]["query_terms"])
    assert brief["beats"][1]["query_terms"], "empty beat should backfill"


def test_brief_failsoft_on_llm_error():
    orig = _patch(lambda **k: (_ for _ in ()).throw(RuntimeError("LLM down")))
    try:
        brief = VD.plan_beat_visuals("China unveils $8k humanoid robot", _BEATS)
    finally:
        llm.chat_json_reason = orig
    assert len(brief["beats"]) == 3, "must still return one brief per beat"
    # robotics topic -> robot footage in the fallback, never the literal headline
    joined = " ".join(q for b in brief["beats"] for q in b["query_terms"]).lower()
    assert "robot" in joined, joined


def test_relevance_flags_offtopic():
    orig = _patch(lambda **k: {"beats": [
        {"score": 90, "ok": True, "why": "on topic"},
        {"score": 20, "ok": False, "why": "random escalator clip"},
    ], "overall": 55})
    try:
        res = VD.score_relevance(_BEATS[:2], ["ai chatbot screen", "man on escalator"])
    finally:
        llm.chat_json_reason = orig
    assert res["beats"][1]["ok"] is False
    assert res["overall"] == 55


def test_relevance_failsoft_neutral():
    orig = _patch(lambda **k: (_ for _ in ()).throw(RuntimeError("judge down")))
    try:
        res = VD.score_relevance(_BEATS, ["a", "b", "c"])
    finally:
        llm.chat_json_reason = orig
    assert len(res["beats"]) == 3 and "_judge_error" in res


def _run() -> int:
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t(); print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1; print(f"  FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1; print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
