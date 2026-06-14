"""Skill-driven, niche-filtered prompt builder (2026-06-04).

Operator: "the reasoning model should USE a skill to make the prompt in proper order,
not randomly." This is the runtime bridge: it composes the story/scene prompt from
(a) the NICHE PROFILE (niche_profiles.py — tone/pacing/hooks/visual vocab), and
(b) the VideoDrafter entity-pinning method (identify the story's key ENTITIES; every
scene's visual must name one of them) so SCENES MATCH THE CONCEPT.

Research lineage:
  - VideoDrafter (videodrafter.github.io): per-scene event + entity list; reuse the
    SAME detailed entities as visual anchors across scenes -> consistency.
  - youtube-shorts-pipeline: per-niche profile + niche visual vocabulary; LLM emits
    the b-roll prompt alongside each script line, grounded only in research.
  - our skills: scriptwriting-shortform, scene-generation, viral-faceless-edu-lanes,
    video-hook, system-design-explainer-lanes (source of the craft below).
"""
from __future__ import annotations

from typing import Any

from . import niche_profiles as _np


def build_story_directives(topic: str, mode: str = "news") -> str:
    """The niche-filtered, skill-driven, entity-pinned directive block appended to
    the story system prompt. Returns plain text the reasoning model follows."""
    p = _np.profile_for(mode, topic)
    vocab = ", ".join(p["visual_vocab"][:10])
    banned = ", ".join(_np.banned_openers())
    hooks = "\n".join("  - " + h for h in p["hooks"])
    lo, hi = p["word_budget"]
    return f"""NICHE = {p['label']} | FIELD = {p['field']}.
Write ONLY about this field. If the research is off-field, output {{"abort":"off_field"}}.

VOICE & PACING (skill: scriptwriting-shortform):
- Tone: {p['tone']}. Pacing: {p['pacing']}.
- ~{p['wpm']} WPM; total spoken {lo}-{hi} words; every sentence <= 14 words; concrete
  nouns + active verbs; cut filler. Banned openers: {banned}.
- STRUCTURE: {p['structure']}.

HOOK (pick ONE archetype, first 3 words = pattern interrupt):
{hooks}

ENTITY-PINNING (method: VideoDrafter — THIS is what makes scenes match the concept):
- First identify the story's KEY ENTITIES from the research: {p['entities_hint']}.
- EVERY beat must name a real specific entity/number/mechanism from the research —
  never generic 'science'/'technology' filler. If a detail isn't in the research, omit it.
- For each beat give `visual_entity` (the named thing the scene shows) AND `visual_query`
  (a 2-4 word CONCRETE filmable noun for stock search). The visual_query MUST come from
  this niche visual vocabulary (or be equally concrete + on-field):
    {vocab}
  NEVER use the literal headline or ambiguous words (racks/spark/platform/factory/
  warehouse) — they return the WRONG footage.

Be specific to "{topic}". Match every visual to its beat's entity."""


def visual_vocab(mode: str = "news", topic: str = "") -> list[str]:
    return list(_np.profile_for(mode, topic)["visual_vocab"])


def is_ambiguous_query(q: str) -> bool:
    ql = (q or "").lower()
    return any(w in ql for w in _np.AMBIGUOUS_VISUAL_TERMS)


# On-field visual tokens — a query must contain at least one to be trusted as-is.
_ONFIELD_TOKENS = (
    "server", "data center", "datacenter", "chip", "circuit", "gpu", "cpu", "code",
    "coding", "developer", "laptop", "screen", "monitor", "terminal", "ai", "robot",
    "humanoid", "neural", "network", "database", "cloud", "cable", "hardware",
    "lab", "dna", "algorithm", "interface", "software", "computer", "machine",
)


def safe_visual_query(q: str, mode: str = "news", topic: str = "") -> str:
    """Return q ONLY if it's a concrete, on-field visual; otherwise snap to the niche
    vocab. Guards against BOTH the ambiguous-term bug ('racks'->warehouse) AND
    off-field clips ('fire', 'man on escalator') by requiring an on-field token."""
    q = (q or "").strip()
    ql = q.lower()
    vocab = visual_vocab(mode, topic)
    if (not q or is_ambiguous_query(q) or len(q.split()) > 5
            or not any(tok in ql for tok in _ONFIELD_TOKENS)):
        return vocab[0]
    return q
