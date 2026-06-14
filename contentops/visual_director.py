"""Visual director — turns a news/edu STORY into per-beat VISUAL BRIEFS, and
scores chosen visuals for topic relevance (2026-06-04).

THE FIX for "every video shows a random unrelated clip": the old pipeline searched
Pexels with the LITERAL headline ("OpenAI launches GPT-5.5 with major reasoning
gains") — Pexels has no such footage, so it returned a man on an escalator.

Here the LLM reads the story and emits, PER BEAT, concrete VISUAL NOUNS Pexels
actually has ("ai data center servers", "person coding on laptop"), constrained by
the real entities (OpenAI, GPT-5.5) with must-show / avoid hints. A second LLM call
scores each chosen clip's query against the beat text so an off-entity clip is
rejected — the relevance gate the mechanical QA never had.

Model routing (use the fleet efficiently):
  - briefs + relevance: chat_json_reason(tier="hero") = Opus 4.6, falls back to
    GPT-5.5 / Gemini / local automatically inside llm.py (we hit Gemini 429 before).
Fail-soft: any LLM failure returns sensible defaults so a render never hard-crashes;
but the relevance GATE can still mark a video qa_failed (caller blocks publish).
"""
from __future__ import annotations

import json
import re
from typing import Any

# Generic stock terms that read as "random b-roll" — used to detect lazy queries.
_GENERIC = {"technology", "business", "computer", "office", "people", "abstract",
            "background", "futuristic", "digital", "innovation", "success", "data"}


BRIEF_SYSTEM = """You are the VISUAL DIRECTOR for a faceless AI-news / explainer short.
Given the STORY (headline + per-beat narration) and the real ENTITIES, produce, FOR
EACH BEAT, a concrete visual plan for stock-footage search.

HARD RULES:
- query_terms: 2-3 SHORT searchable phrases of CONCRETE VISUAL NOUNS that real
  stock libraries (Pexels) actually have. Think "what could a camera film?"
  GOOD: "data center servers", "person coding laptop", "robot arm factory",
        "humanoid robot walking", "circuit board macro", "stock chart rising".
  BAD (banned — too abstract, returns random clips): "innovation", "technology",
        "OpenAI launches GPT-5.5", "the future of AI", "business success".
- Ground each beat in what it's ABOUT: a model/launch -> screens, code, chips,
  datacenters; robotics -> robots/factories; chips -> wafers/GPUs/server racks;
  bio-AI -> labs, DNA, microscopes.
- must_show: the one thing the viewer must see (e.g. "a humanoid robot").
- avoid: things that would look wrong/off-topic for THIS beat.
- anchor: true for the ONE beat that should use the real source image/logo if
  available (usually the hook/announcement beat).

Output JSON ONLY:
{
  "entities": ["OpenAI", "GPT-5.5", ...],
  "beats": [
    {"query_terms": ["...","..."], "must_show": "...", "avoid": "...", "anchor": false}
  ]
}
One beats[] entry per input beat, in order.
"""


def plan_beat_visuals(topic: str, beats: list[dict], research_block: str = "") -> dict[str, Any]:
    """LLM -> {entities, beats:[{query_terms, must_show, avoid, anchor}]}.
    Fail-soft: on any error returns entity-derived defaults so search still works."""
    narrations = [f"{i+1}. {(b.get('narration') or b.get('text') or '')}" for i, b in enumerate(beats)]
    user = (f"TOPIC: {topic}\n\nSTORY BEATS:\n" + "\n".join(narrations) +
            f"\n\nRESEARCH (for entity names):\n{research_block[:1200]}\n\n"
            f"Produce the visual plan JSON ({len(beats)} beats).")
    try:
        from contentops.llm import chat_json_reason
        out = chat_json_reason(system=BRIEF_SYSTEM, user=user, max_tokens=1200,
                               temperature=0.4, tier="hero")
    except Exception as ex:  # noqa: BLE001
        print(f"[visual_director] brief LLM failed: {type(ex).__name__}: {ex}; using defaults")
        out = {}
    return _sanitize_brief(out, topic, beats)


def _sanitize_brief(out: dict, topic: str, beats: list[dict]) -> dict[str, Any]:
    """Guarantee a well-shaped brief with one entry per beat; backfill defaults and
    strip banned/generic query terms."""
    ents = [e for e in (out.get("entities") or []) if isinstance(e, str) and e.strip()]
    if not ents:
        ents = _fallback_entities(topic)
    raw = out.get("beats") or []
    fixed: list[dict] = []
    for i, b in enumerate(beats):
        src = raw[i] if i < len(raw) and isinstance(raw[i], dict) else {}
        terms = [t.strip() for t in (src.get("query_terms") or []) if isinstance(t, str) and t.strip()]
        terms = [t for t in terms if t.lower() not in _GENERIC and len(t.split()) >= 2][:3]
        if not terms:
            terms = _fallback_terms(topic, ents)
        fixed.append({
            "query_terms": terms,
            "must_show": (src.get("must_show") or "").strip(),
            "avoid": (src.get("avoid") or "").strip(),
            "anchor": bool(src.get("anchor")) or (i == 0 and not any(x.get("anchor") for x in raw if isinstance(x, dict))),
        })
    return {"entities": ents, "beats": fixed}


def _fallback_entities(topic: str) -> list[str]:
    return re.findall(r"\b([A-Z][a-zA-Z0-9.\-]{2,})\b", topic or "")[:4] or ["AI"]


def _fallback_terms(topic: str, entities: list[str]) -> list[str]:
    """Topic-aware defaults that are still real footage (never the literal headline)."""
    t = (topic or "").lower()
    if any(k in t for k in ("robot", "humanoid", "optimus")):
        return ["humanoid robot walking", "robot arm factory"]
    if any(k in t for k in ("chip", "gpu", "nvidia", "silicon", "tpu", "wafer")):
        return ["computer chip macro", "data center servers"]
    if any(k in t for k in ("quantum",)):
        return ["quantum computer hardware", "laboratory equipment"]
    if any(k in t for k in ("bio", "protein", "drug", "gene", "dna", "medical")):
        return ["dna helix animation", "science laboratory"]
    # default AI-software story
    return ["data center servers", "person coding on laptop"]


# ── relevance scoring (Step C — the gate the mechanical QA lacked) ───────────

RELEVANCE_SYSTEM = """You are a VISUAL QA judge for a faceless AI/CS news short. For each
beat you get the spoken NARRATION and the search QUERY used to pick its stock clip.

CALIBRATION (important — judge like a real short-form editor, not a literalist):
- Faceless AI/CS shorts use REPRESENTATIVE atmosphere b-roll (code on screens, server
  rooms, chips, data centers, robots). A literal stock clip of every abstract concept
  (e.g. a "pricing page" or "token context") does NOT exist — so an ON-FIELD clip that
  reasonably EVOKES the beat is GOOD (score 7-9), not a fail.
- FAIL (score <5) only when the clip is OFF-FIELD or random for a tech story:
  office/people/nature/sports/abstract/warehouse/fire/escalator, or clearly the wrong
  subject (a robot clip on a pure-software story).
- The ANCHOR beat usually uses the real source article/logo — that's strongest (9-10).

Output JSON ONLY:
{"beats":[{"score":0-100,"ok":true|false,"why":"<=12 words"}], "overall":0-100}
One beats[] entry per input, in order. overall = holistic: do the clips stay on-field
and tell ONE consistent AI/CS story? (Don't punish representative b-roll.)
"""


def score_relevance(beats: list[dict], chosen_queries: list[str]) -> dict[str, Any]:
    """LLM scores each beat's chosen query vs its narration. Fail-soft: on error
    returns a neutral pass (we don't block a render on judge failure, but a real
    low score DOES block — caller decides on `overall`)."""
    rows = []
    for i, b in enumerate(beats):
        q = chosen_queries[i] if i < len(chosen_queries) else ""
        rows.append(f"{i+1}. NARRATION: {(b.get('narration') or b.get('text') or '')!r}  | CLIP QUERY: {q!r}")
    user = "BEATS:\n" + "\n".join(rows) + "\n\nScore each beat + overall."
    try:
        from contentops.llm import chat_json_reason
        out = chat_json_reason(system=RELEVANCE_SYSTEM, user=user, max_tokens=900,
                               temperature=0.2, tier="hero")
    except Exception as ex:  # noqa: BLE001
        print(f"[visual_director] relevance LLM failed: {type(ex).__name__}: {ex}; neutral pass")
        return {"beats": [{"score": 70, "ok": True, "why": "judge unavailable"} for _ in beats],
                "overall": 70, "_judge_error": str(ex)}
    rb = out.get("beats") or []
    norm = []
    for i in range(len(beats)):
        r = rb[i] if i < len(rb) and isinstance(rb[i], dict) else {}
        sc = int(r.get("score", 0) or 0)
        norm.append({"score": sc, "ok": bool(r.get("ok", sc >= 55)), "why": (r.get("why") or "")[:60]})
    overall = int(out.get("overall", round(sum(x["score"] for x in norm) / max(1, len(norm)))))
    return {"beats": norm, "overall": overall}
