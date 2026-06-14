"""RelevanceGate — the per-beat voice↔visual coherence check.

This is the agent that prevents the "voiceover-as-visual" failure mode the
operator screenshotted on script_39 (Apr 29). After AssetSourcer produces a
clip for each beat, this gate scores HOW WELL the clip's content matches
what the voiceover is saying. If a beat scores below the threshold (default
0.70 — operator target), the gate emits BeatRequiresRetry which routes back
to AssetSourcer with a different strategy (e.g. wan2gp prompt rewrite,
fallback to entity_logo, etc.).

The CORE function — `score_beat()` — is intentionally a single, focused
algorithm that YOU pick. Three valid approaches exist; each has tradeoffs.
The rest of this file is plumbing that calls your function in a loop.

Wired via env:
  RELEVANCE_THRESHOLD     default 0.70  (operator's "≥70% sync" target)
  RELEVANCE_MAX_RETRIES   default 2     (per-beat retry cap before shipping
                                         the low-score asset and letting
                                         QAReviewer flag it)
"""
from __future__ import annotations

import os
from pathlib import Path
from statistics import mean
from typing import Optional

from .events import (
    AssetsReady,
    Beat,
    BeatRequiresRetry,
    PipelineEvent,
    RelevanceGatePass,
)

DEFAULT_THRESHOLD = float(os.environ.get("RELEVANCE_THRESHOLD", "0.70"))
MAX_RETRIES_PER_BEAT = int(os.environ.get("RELEVANCE_MAX_RETRIES", "2"))


# ─── Strategy fallback table ────────────────────────────────────────────────
# When a strategy fails relevance, what does AssetSourcer try next?
# Order is preference: highest-quality alternative first, text_card last.

STRATEGY_FALLBACK: dict[str, list[str]] = {
    "wan2gp":          ["ltx", "pexels", "entity_logo", "text_card"],
    "ltx":             ["wan2gp", "pexels", "entity_logo", "text_card"],
    "entity_headshot": ["entity_logo", "pexels", "text_card"],
    "entity_logo":     ["pexels", "text_card"],
    "data_viz":        ["pexels", "text_card"],
    "pexels":          ["entity_logo", "text_card"],
    "text_card":       [],  # last resort, no further fallback
    "avatar_only":     [],  # avatar takes the whole frame; no asset to swap
}


def next_strategy(failed: str, exhausted: list[str]) -> Optional[str]:
    """Pick the next strategy from the fallback chain that hasn't been tried yet."""
    for candidate in STRATEGY_FALLBACK.get(failed, []):
        if candidate not in exhausted:
            return candidate
    return None


# ════════════════════════════════════════════════════════════════════════════
# ⭐ YOUR CONTRIBUTION ⭐
# ════════════════════════════════════════════════════════════════════════════

def score_beat(
    voiceover: str,
    asset_caption: Optional[str],
    asset_path: Optional[Path],
    *,
    scene_type: Optional[str],
    research_entities: Optional[list[str]] = None,
) -> tuple[float, str]:
    """Return (score: 0.0..1.0, reasoning: str) for one beat.

    A score >= RELEVANCE_THRESHOLD (default 0.70) means "the visual is
    related enough to what the voiceover is saying — keep it."
    A score < threshold triggers retry with a different asset strategy.

    INPUTS
    ──────
      voiceover          The spoken text for this beat
                         (e.g. "Grubhub uses four encrypted tokens server-side.")

      asset_caption      Description of the asset. If wan2gp generated it,
                         this is the prompt that produced it. If Pexels, the
                         clip's title/tags. If entity_cast, the entity name.
                         May be None — in which case fall back to filename
                         analysis or call a vision model on asset_path.

      asset_path         Path to the rendered clip / image. Open from here
                         if you need to inspect pixels (CLIP, BLIP, etc.).

      scene_type         hook | evidence | entity_headshot | entity_logo |
                         data_viz | ambient_broll | reaction | cta_terminal
                         Different scene_types tolerate different strictness:
                           entity_headshot → must hard-match the entity
                           data_viz        → must show numbers/charts
                           ambient_broll   → tolerates loose thematic match
                           hook            → high strictness (3-second filter)

      research_entities  Entities surfaced by the research stage
                         (e.g. ["Grubhub", "GetYourGuide", "ChatGPT"]).
                         If the voiceover mentions one AND the asset
                         caption mentions the same one, that's a strong
                         positive signal — bump the score.

    THREE VALID APPROACHES — pick one (or the hybrid below)
    ───────────────────────────────────────────────────────

    1. EMBEDDING SIMILARITY (sentence-transformers, ~50ms, local, free)
       Pros: fast, deterministic, runs offline, no API cost.
       Cons: rates conceptual matches highly even when the visual isn't
             the specific thing the voiceover is describing. ("AI" voice
             over generic robot stock will rate ~0.6 even if irrelevant.)
       Sketch:
         from sentence_transformers import SentenceTransformer, util
         model = SentenceTransformer("all-MiniLM-L6-v2")  # ~80MB cached
         emb_v = model.encode(voiceover, convert_to_tensor=True)
         emb_a = model.encode(asset_caption or "", convert_to_tensor=True)
         score = float(util.cos_sim(emb_v, emb_a)[0][0])
         return score, f"emb_cos_sim={score:.2f}"

    2. LLM JUDGE (gpt-4o-mini or local Qwen3-8B, ~1.5s, ~$0.0001/call)
       Pros: most accurate, understands visual specificity, can reason
             about scene_type expectations.
       Cons: slower, costs money (negligible at ContentOps scale), needs
             network or local llama-server up.
       Sketch:
         from contentops.llm import call as call_llm
         prompt = (
           f"Voice: {voiceover}\\n"
           f"Asset caption: {asset_caption}\\n"
           f"Scene type: {scene_type}\\n"
           "Rate 0.0..1.0 how well the asset visually represents what the "
           "voice is saying. Reply JSON: {\\"score\\": float, \\"why\\": str}"
         )
         resp = call_llm(prompt, max_tokens=80, temperature=0.1)
         d = json.loads(resp)
         return float(d["score"]), d.get("why", "")

    3. KEYWORD + ENTITY OVERLAP (1ms, free, scene-type-aware)
       Pros: fastest, no dependencies, transparent, easy to debug.
       Cons: brittle to synonyms ("car"/"vehicle"), weak on abstract beats.
       Sketch:
         import re
         vw = set(re.findall(r"\\w{3,}", voiceover.lower()))
         aw = set(re.findall(r"\\w{3,}", (asset_caption or "").lower()))
         entity_bonus = 0.0
         if research_entities:
             for e in research_entities:
                 el = e.lower()
                 if el in voiceover.lower() and el in (asset_caption or "").lower():
                     entity_bonus = 0.30  # strong positive — entity match
                     break
         overlap = len(vw & aw) / max(len(vw), 1)
         tolerance = {"ambient_broll": 0.15, "hook": 0.20}.get(scene_type or "", 0.25)
         score = min(1.0, overlap / tolerance + entity_bonus)
         return score, f"kw_overlap={overlap:.2f}+entity={entity_bonus:.2f}"

    HYBRID (recommended starting point)
    ───────────────────────────────────
       Try keyword+entity first (1ms). If it returns < 0.5 OR > 0.85,
       trust it (clear signal). If 0.5..0.85 (ambiguous), escalate to
       embedding similarity. Only escalate to LLM judge if embedding still
       ambiguous AND it's a hook or CTA beat (high-value frames where
       getting it right matters most).

    ──────────────────────────────────────────────────────────────────────────
    Implement below. Return (score, reasoning_short_str). Keep it under ~15
    lines if you can — this fires per beat × per retry, so latency matters.
    Once your function returns real scores, the pipeline will start
    rejecting the text-card visuals automatically.
    ──────────────────────────────────────────────────────────────────────────
    """
    # Hybrid: deterministic keyword+entity overlap as a cheap first pass; for
    # anything it would REJECT, get a real opinion from the local Qwen judge
    # before triggering an expensive retry. Genuinely agentic on the decisions
    # that matter (rejections), free/fast on clear matches, and graceful — if
    # the model is unavailable we keep the keyword verdict instead of blocking.
    import re

    vw = set(re.findall(r"\w{3,}", voiceover.lower()))
    aw = set(re.findall(r"\w{3,}", (asset_caption or "").lower()))
    vlow = voiceover.lower()
    alow = (asset_caption or "").lower()

    entity_bonus = 0.0
    for e in research_entities or []:
        el = e.lower()
        if el and el in vlow and el in alow:
            entity_bonus = 0.30  # voice + visual name the same entity — strong signal
            break

    overlap = len(vw & aw) / max(len(vw), 1)
    tolerance = {"ambient_broll": 0.15, "hook": 0.20}.get(scene_type or "", 0.25)
    kw_score = min(1.0, overlap / tolerance + entity_bonus)

    # Cheap accept: clear keyword/entity match — no need to spend a model call.
    if kw_score >= DEFAULT_THRESHOLD:
        return round(kw_score, 3), f"kw_pass overlap={overlap:.2f}+ent={entity_bonus:.2f}"

    # No caption to reason about — keyword verdict is all we have.
    if not asset_caption:
        return round(kw_score, 3), f"kw_reject(no_caption)={kw_score:.2f}"

    # About to reject on weak keywords (brittle to synonyms/abstraction) — ask the
    # local Qwen judge whether the visual really matches the voice.
    try:
        from contentops.llm import local_json

        sys_p = (
            "You are a strict video relevance judge. Given a voiceover line and a "
            "description of the visual shown during it, rate 0.0-1.0 how well the "
            "visual represents what the voice is saying. Be harsh: generic stock "
            "that only shares a theme scores < 0.5; only a visual that depicts the "
            "specific thing scores > 0.7."
        )
        user_p = (
            f"Voiceover: {voiceover}\n"
            f"Visual asset: {asset_caption}\n"
            f"Scene type: {scene_type}\n"
            'Reply JSON: {"score": <0..1>, "why": "<=8 words"}'
        )
        d = local_json(sys_p, user_p, max_tokens=80, temperature=0.1)
        score = max(0.0, min(1.0, float(d["score"])))
        why = str(d.get("why", "llm"))[:50]
        return round(score, 3), f"llm_judge={score:.2f}:{why}"
    except Exception:
        # Model unavailable or bad output — keep the deterministic verdict.
        return round(kw_score, 3), f"kw_reject(llm_unavail)={kw_score:.2f}"


# ════════════════════════════════════════════════════════════════════════════
# ↑ END YOUR CONTRIBUTION ↑
# Below: the gate-loop plumbing that calls score_beat() per beat.
# ════════════════════════════════════════════════════════════════════════════


def evaluate(
    event: AssetsReady,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    research_entities: Optional[list[str]] = None,
) -> list[PipelineEvent]:
    """Score every beat. Mutates beats in place with relevance_score /
    relevance_passed / relevance_reasoning.

    Returns:
      [RelevanceGatePass]                — if all beats cleared
      [BeatRequiresRetry, ...]           — one per beat below threshold that
                                            still has retries left
    """
    out: list[PipelineEvent] = []
    failing: list[Beat] = []

    for beat in event.beats:
        score, reason = score_beat(
            voiceover=beat.voiceover,
            asset_caption=beat.asset_caption,
            asset_path=Path(beat.asset_path) if beat.asset_path else None,
            scene_type=beat.scene_type,
            research_entities=research_entities,
        )
        beat.relevance_score = score
        beat.relevance_reasoning = reason
        beat.relevance_passed = score >= threshold

        if not beat.relevance_passed:
            failing.append(beat)

    if not failing:
        scores = [b.relevance_score or 0.0 for b in event.beats]
        out.append(RelevanceGatePass(
            correlation_id=event.correlation_id,
            script_id=event.script_id,
            emitter="relevance_gate",
            beats=event.beats,
            avg_score=mean(scores) if scores else 0.0,
            min_score=min(scores) if scores else 0.0,
        ))
        return out

    # Some beats failed — emit a retry event per beat that hasn't exhausted retries.
    # Beats that HAVE exhausted retries stay in the event bus; QAReviewer will flag
    # them as critical issues so they surface to the operator instead of silently
    # shipping a bad video.
    for beat in failing:
        if beat.retry_count >= MAX_RETRIES_PER_BEAT:
            continue
        current_strategy = beat.asset_strategy or "pexels"
        nxt = next_strategy(
            current_strategy,
            beat.failed_strategies + [current_strategy],
        )
        out.append(BeatRequiresRetry(
            correlation_id=event.correlation_id,
            script_id=event.script_id,
            emitter="relevance_gate",
            beat_id=beat.id,
            failed_strategy=current_strategy,
            next_strategy=nxt,
            reason=beat.relevance_reasoning or "below_threshold",
            relevance_score=beat.relevance_score or 0.0,
        ))

    # If ALL failing beats are out of retries (no BeatRequiresRetry emitted),
    # we still have to unblock the pipeline. Emit a degraded RelevanceGatePass
    # so the renderer proceeds and QAReviewer sees the low scores. Trade-off:
    # a slightly-below-threshold video is better than a stalled queue.
    if not out:
        scores = [b.relevance_score or 0.0 for b in event.beats]
        out.append(RelevanceGatePass(
            correlation_id=event.correlation_id,
            script_id=event.script_id,
            emitter="relevance_gate",
            beats=event.beats,
            avg_score=mean(scores) if scores else 0.0,
            min_score=min(scores) if scores else 0.0,
        ))

    return out
