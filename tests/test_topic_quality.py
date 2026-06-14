"""Tests for topic-quality reject/boost + re-ranking (plan._topic_quality,
_pick_topic_from_queue). Operator: stop making 'Moon Owls NFT' videos; prefer
quantum / AI-hardware / robotics / bio-AI.

Standalone:  python tests/test_topic_quality.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.gettempdir()) / "contentops_topicq_test.db"
os.environ["CONTENTOPS_DB_PATH"] = str(_TMP_DB)
if _TMP_DB.exists():
    _TMP_DB.unlink()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import db  # noqa: E402
from contentops.agentic import plan  # noqa: E402

_BODY = ("A detailed grounded article body well over eighty characters long so the "
         "unverifiable filter accepts the item cleanly for this ranking test here.")


def _wipe():
    with db.connect() as con:
        con.execute("DELETE FROM shipped_ledger")


def _item(title, score, niche="AI"):
    return {"title": title, "score": score, "niche": niche,
            "url": "https://example.com/a", "summary": _BODY}


def test_rejects_junk():
    allowed, _, why = plan._topic_quality("Moon Owls NFT plunges to near zero", "AI")
    assert not allowed and "low-signal" in why, why
    for junk in ["Free airdrop giveaway", "New meme coin presale", "Crypto giveaway pump"]:
        assert not plan._topic_quality(junk)[0], junk


def test_boosts_cool_beats():
    assert plan._topic_quality("Quantum AI breakthrough at Google", "AI")[1] > 0
    assert plan._topic_quality("Nvidia and Microsoft build local AI chip")[1] > 0
    assert plan._topic_quality("China's $8k humanoid robot vs Tesla Optimus")[1] > 0
    # a generic-but-fine topic: allowed, little/no boost
    allowed, boost, _ = plan._topic_quality("A new productivity tip")
    assert allowed and boost == 0


def test_boost_beats_higher_raw_score():
    _wipe()
    # junk has a HIGHER raw score but must be rejected; robotics wins over generic.
    state = {"viral_top_5": [
        _item("Moon Owls NFT crashes 99%", 99),                 # rejected
        _item("Generic AI productivity roundup", 90),           # allowed, no boost
        _item("China ships $8k humanoid robot worldwide", 70),  # boosted -> should win
    ]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "China ships $8k humanoid robot worldwide", title


def test_junk_only_returns_none():
    _wipe()
    state = {"viral_top_5": [_item("Moon Owls NFT giveaway airdrop", 95)]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title is None, title


def test_news_relevance_allowlist():
    # News lane: must be about a major AI player/theme.
    assert plan._topic_quality("OpenAI launches GPT-6", "AI", require_relevant=True)[0]
    assert plan._topic_quality("Anthropic ships Claude update", "AI", require_relevant=True)[0]
    assert plan._topic_quality("Google Gemini beats benchmarks", "AI", require_relevant=True)[0]
    # Off-topic news -> skipped when relevance required.
    allowed, _, why = plan._topic_quality("Local bakery wins award", "news", require_relevant=True)
    assert not allowed and "allowlist" in why, why
    # Same off-topic item is fine when relevance is NOT required (education lane).
    assert plan._topic_quality("How sourdough fermentation works", "education")[0]


def test_offtopic_news_filtered_in_picker():
    _wipe()
    state = {"viral_top_5": [
        _item("Celebrity gossip roundup", 95, niche="news"),       # skipped (not AI)
        _item("Anthropic releases Claude 4 update", 80, niche="AI"),  # AI -> chosen
    ]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "Anthropic releases Claude 4 update", title


def test_system_design_inspiration_does_not_need_ai_allowlist():
    _wipe()
    state = {"viral_top_5": [
        _item("System Design: Scaling Webhooks to 10 Million Events/Day", 85,
              niche="system_design"),
        _item("Local bakery wins award", 95, niche="news"),
    ]}
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "System Design: Scaling Webhooks to 10 Million Events/Day", title


def test_recent_abandoned_topic_is_skipped():
    _wipe()
    state = {
        "recent_abandoned_topics": ["RAGs vs Agents"],
        "viral_top_5": [
            _item("RAGs vs Agents", 99, niche="education"),
            _item("System Design: Scaling Webhooks to 10 Million Events/Day", 85,
                  niche="system_design"),
        ],
    }
    title, _ = plan._pick_topic_from_queue(state)
    assert title == "System Design: Scaling Webhooks to 10 Million Events/Day", title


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
