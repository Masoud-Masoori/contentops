"""Tests for niche_profiles + prompt_craft (skill-driven, niche-filtered, entity-pinned).
Standalone:  python tests/test_prompt_craft.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import prompt_craft as PC, niche_profiles as NP  # noqa: E402


def test_niche_routing():
    assert NP.profile_for("news", "OpenAI GPT-5.5")["id"] == "ai_news"
    assert NP.profile_for("education", "How TCP handshake works")["id"] == "cs_concept"
    assert NP.profile_for("education", "How RAG works")["id"] == "ai_education"


def test_directives_have_skill_craft_and_entity_pinning():
    d = PC.build_story_directives("OpenAI GPT-5.5", "news")
    assert "ENTITY-PINNING" in d
    assert "HOOK" in d and "curiosity_gap" in d
    assert "visual_query" in d and "visual_entity" in d
    assert "data center server room" in d  # niche vocab injected
    assert "off_field" in d
    assert "OpenAI GPT-5.5" in d  # specialized to topic


def test_safe_query_rejects_ambiguous():
    # the warehouse bug
    assert PC.safe_visual_query("gpu server racks", "news", "Nvidia") != "gpu server racks"
    assert PC.safe_visual_query("a factory floor", "news", "x") != "a factory floor"


def test_safe_query_rejects_offfield():
    # 'fire' / 'man on escalator' must NOT pass
    assert PC.safe_visual_query("fire", "news", "Anthropic") != "fire"
    assert PC.safe_visual_query("man on escalator", "news", "x") != "man on escalator"


def test_safe_query_keeps_good_onfield():
    assert PC.safe_visual_query("ai chatbot interface", "news", "OpenAI") == "ai chatbot interface"
    assert PC.safe_visual_query("computer chip macro", "news", "Nvidia") == "computer chip macro"


def test_safe_query_empty_defaults_to_vocab():
    out = PC.safe_visual_query("", "news", "x")
    assert out in PC.visual_vocab("news", "x")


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
