"""Diagram-explainer DATA layer (2026-05-30).

For CONCEPT videos (RAG, vector embeddings, attention, model distillation, etc.)
the right primitive is NOT generic stock b-roll — it's a real ANIMATED DIAGRAM
that gets drawn beat-by-beat as SisterProject narrates. This module owns the SPEC
schema + the Opus-tier prompt that turns a concept into a clean, accurate,
animatable graph + narration script.

Pipeline (scripts/make_diagram_video.py):
    research_topic(topic)              -> grounded facts + citations
    generate_diagram_spec(topic, ...)  -> THIS MODULE: spec JSON
    synth voice for each beat          -> per-beat WAV + word timings
    Remotion DiagramExplainerVideo     -> dagre layout + spring() animations
    ffmpeg mux + QA                    -> final 9:16 master

Why a separate module from animated_infographic/: that older Pillow-based path
produced the 0/10 RAG video the operator rejected (random stock + wrong-shape
boxes). This is a clean redesign — dagre layout + Remotion motion + Opus-tier
spec generation.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

# Hard caps — pushed to the LLM in the prompt AND enforced in validate(). 7
# nodes is the comfortable max on a 9:16 phone screen at our node size; more
# and dagre crams them or the labels truncate. 12 edges is similarly the
# legibility ceiling — past that, the diagram reads as spaghetti.
MAX_NODES = 7
MAX_EDGES = 12
MAX_LABEL_CHARS = 22       # node label
MAX_SUBLABEL_CHARS = 28    # optional second line under the label
MAX_EDGE_LABEL_CHARS = 14
MAX_BEATS = 7              # 25-40s @ 4-6s/beat
MAX_NARRATION_WORDS = 22   # per beat — keeps cadence punchy

# Allowed shape / role / layout / style enums. Locked so the Remotion renderer
# only needs to handle a small set; LLM gets these in the prompt.
SHAPES = ("box", "circle", "cylinder", "diamond", "pill")
ROLES = ("input", "process", "data", "decision", "output")
LAYOUTS = ("TB", "LR")
EDGE_STYLES = ("solid", "dashed")


# ── The locked spec prompt ────────────────────────────────────────────────────
# Optimized for Opus 4.6 (tier="hero" in chat_json_reason). Targets a
# concept-explainer 9:16 short. SisterProject's voice. Hormozi hook. Your Brand CTA.
DIAGRAM_SYSTEM_PROMPT = f"""You are a top concept-explainer architect for AI-news/AI-education
shorts. You design CLEAN, ACCURATE animated diagrams + write the tight spoken
script that gets drawn beat-by-beat, narrated by SisterProject (warm, confident FEMALE
voice). Hormozi-grade hook discipline. Your Brand brand.

The output drives a Remotion + dagre composition: each "narration_beat" is a
spoken sentence whose `highlight_nodes` / `highlight_edges` light up as SisterProject
says them. Wrong diagram = wrong video. The PRIMARY goal is technical accuracy
of the concept; the SECONDARY goal is animation-friendly structure.

HARD CONSTRAINTS (will be rejected if violated):
- Diagram: ≤{MAX_NODES} nodes, ≤{MAX_EDGES} edges. Fewer is BETTER.
- Node labels: ≤{MAX_LABEL_CHARS} chars uppercase-friendly. Sublabel (optional, second line): ≤{MAX_SUBLABEL_CHARS}.
- Edge labels: ≤{MAX_EDGE_LABEL_CHARS} chars or "".
- Layout: "TB" (top→bottom — DEFAULT, best for sequential flows like RAG) or "LR" (left→right, only if the concept is clearly horizontal).
- Beats: 4–{MAX_BEATS} narration_beats, each ≤{MAX_NARRATION_WORDS} spoken words.
- Every beat's highlight IDs must exist in nodes/edges.

SHAPES (pick the semantically right one — readers learn from shape too):
  box      = generic process/component (default for most things)
  circle   = entry/exit point (User Query, Final Answer)
  cylinder = data store (Vector DB, Knowledge Base, Cache)
  diamond  = decision/router (Is it cached? Which model?)
  pill     = external API / black-box (LLM, Embedding Model)

ROLES (color theming hint to the renderer):
  input | process | data | decision | output

EDGE STYLE: "solid" for the main flow, "dashed" for secondary/optional/feedback.

NARRATION (Hormozi-grade hook discipline · Your Brand brand · BUILD-tension-then-REVEAL —
SAME contract as the news pipeline, applied to concept explainers):

HOOK (spoken BEFORE the diagram appears — make them STOP scrolling):
  ≤14 words, present tense, curiosity gap or hard claim. End on "…" or a hard claim.
  Good: "Everyone uses RAG. Almost nobody knows why it actually works…"
        "This one trick makes vector search 100x faster — almost no one uses it."
        "Your chatbot's lying to you. Here's the fix that took 4 lines of code…"
  BANNED openers: "hey", "today", "in this video", "welcome", "let's", "let's talk about".

BEATS (4–{MAX_BEATS}) — teach it as a STORY ARC, not a feature list:
  hook-PAYOFF → key MECHANISM (one step at a time, with a concrete analogy where it
  earns its keep) → WHY it matters (real stakes, real use case) → what's NEXT / the
  one-line takeaway. Build CURIOSITY, then REVEAL. Use concrete specifics: named
  tools, real numbers, x-faster, $-saved, % accuracy lifts.
  Each beat: 1–2 short declarative sentences (5–{MAX_NARRATION_WORDS} words total) that
  ADVANCE the explanation. Match every highlight to what's being said:
    "When you ask a question..."        -> highlight ["user_query"]
    "...it gets embedded into a vector" -> highlight ["embed"] + edge user_query→embed

ACRONYM PRONUNCIATION (matters for TTS — applies to news AND diagram):
  Write acronyms that are PRONOUNCED AS A WORD in TITLE case in the spoken text:
    "Rag" (not "RAG"), "Bert" (not "BERT"), "Gan" (not "GAN"), "Mamba", "Soda" (SOTA).
  Write INITIALISMS that are SPELLED OUT in ALL-CAPS:
    "LLM", "API", "AGI", "GPT", "MLOps", "AI", "ML", "NLP", "ASR", "TTS".
  The on-screen subtitle band uppercases everything visually, so this only affects
  the spoken voice — and gets pronunciation right.

RECAP (separate field): ≤5-word title + 3 punchy bullets (≤7 words each).

CTA (spoken LAST, ALWAYS BRANDED to "Your Brand") — VARY it; don't repeat the same line.
  Pick whichever fits THIS concept best:
    (a) Branded follow: "Follow Your Brand and stay in the loop on the AI that actually matters."
    (b) Topic-SPECIFIC engagement question + follow nudge, e.g. for a RAG video:
        "Are you using RAG or fine-tuning in your stack? Tell us below — and follow Your Brand."
    (c) Soft sales pull tied to the concept, e.g. for an agents video:
        "We build production-grade agentic systems at Your Brand. Follow for the patterns."
  ≤18 words. ALWAYS include "Your Brand". If a question, make it SPECIFIC to this concept
  (reference the actual stakes/names), never a generic "what do you think".

Output JSON ONLY (no prose, no fences):
{{
  "title": "<=8 word concept title",
  "kicker": "AI EXPLAINER" or "AI NEWS",
  "layout": "TB" or "LR",
  "nodes": [
    {{"id": "snake_id", "label": "≤{MAX_LABEL_CHARS} chars", "sublabel": "",
      "shape": "box|circle|cylinder|diamond|pill", "role": "input|process|data|decision|output"}}
  ],
  "edges": [
    {{"from": "src_id", "to": "dst_id", "label": "≤{MAX_EDGE_LABEL_CHARS} chars or empty", "style": "solid|dashed"}}
  ],
  "hook": "≤14 word scroll-stopper",
  "narration_beats": [
    {{"text": "1-2 short sentences", "highlight_nodes": ["id1"], "highlight_edges": [["src","dst"]]}}
  ],
  "recap": {{"title": "≤5 words", "bullets": ["≤7 words", "≤7 words", "≤7 words"]}},
  "cta": "≤18 word Your Brand-branded close"
}}

If the research is too thin to draw the concept correctly, output {{"abort": "insufficient_source"}}.
"""


# ── Public API ────────────────────────────────────────────────────────────────

def generate_diagram_spec(topic: str, research_block: str) -> dict[str, Any]:
    """Opus-tier reasoner -> validated DiagramSpec JSON.

    Routes through chat_json_reason(tier="hero") because diagram accuracy is
    where the whole video lives or dies. The hero tier prefers Opus 4.6 (best
    at architecture-shaped reasoning) with Gemini Pro as the auth-failure
    fallback so a render never hard-blocks on an expired claude /login token.
    """
    from contentops.llm import chat_json_reason
    # FIELD DISAMBIGUATION (2026-06-04): this is an AI / Computer-Science channel.
    # Ambiguous terms MUST take their AI/CS meaning, not the everyday one — e.g.
    # "transformers" = the neural-network architecture (attention, tokens, embeddings),
    # NOT electrical coils; "agent" = AI agent; "model" = ML model; "training" = ML
    # training. (Operator bug: 'How transformers work' rendered an electrical
    # transformer.) If the research is genuinely NOT about AI/CS, output
    # {"abort":"off_field"}.
    try:
        from contentops.prompt_craft import build_story_directives
        niche_block = build_story_directives(topic, "education")
    except Exception:
        niche_block = ""
    user = (f"CONCEPT: {topic}\n\n"
            f"FIELD = ARTIFICIAL INTELLIGENCE & COMPUTER SCIENCE. Interpret every "
            f"ambiguous term in its AI/CS sense ('transformers' = the neural architecture "
            f"with attention/tokens/embeddings, NOT electrical coils). If the research is "
            f"not about AI/CS, output {{\"abort\":\"off_field\"}}.\n\n"
            f"{niche_block}\n\n"
            f"FACT-CHECKED RESEARCH (source of truth — trust this over training memory):\n"
            f"{research_block.strip()}\n\nDesign the diagram spec JSON now. "
            f"Remember: accuracy > cleverness. Fewer nodes > more.")
    spec = chat_json_reason(
        system=DIAGRAM_SYSTEM_PROMPT,
        user=user,
        max_tokens=2400,
        temperature=0.4,
        tier="hero",
    )
    if spec.get("abort"):
        return spec
    errs = validate_diagram_spec(spec)
    if errs:
        # One self-repair pass: hand the errors back to the model.
        repair_user = (f"Your previous JSON had these issues:\n- " + "\n- ".join(errs)
                       + "\n\nFix them ALL and return the corrected JSON. Same schema, same constraints.")
        spec = chat_json_reason(
            system=DIAGRAM_SYSTEM_PROMPT,
            user=user + "\n\n" + repair_user + f"\n\nPrevious draft:\n{json.dumps(spec)}",
            max_tokens=2400,
            temperature=0.3,
            tier="hero",
        )
        errs = validate_diagram_spec(spec)
        if errs:
            spec["_validation_errors"] = errs   # surface, but don't crash the orchestrator
    return spec


def validate_diagram_spec(spec: dict[str, Any]) -> list[str]:
    """Return a list of validation errors. Empty = spec is renderable."""
    errs: list[str] = []
    if not isinstance(spec, dict):
        return [f"spec is not a dict (got {type(spec).__name__})"]

    for k in ("title", "nodes", "edges", "hook", "narration_beats", "recap", "cta"):
        if k not in spec:
            errs.append(f"missing required field: {k}")

    layout = spec.get("layout", "TB")
    if layout not in LAYOUTS:
        errs.append(f"layout must be one of {LAYOUTS}, got {layout!r}")

    nodes = spec.get("nodes") or []
    if not isinstance(nodes, list) or not nodes:
        errs.append("nodes must be a non-empty list")
    elif len(nodes) > MAX_NODES:
        errs.append(f"too many nodes: {len(nodes)} > {MAX_NODES}")
    ids: set[str] = set()
    for i, n in enumerate(nodes if isinstance(nodes, list) else []):
        if not isinstance(n, dict):
            errs.append(f"nodes[{i}] is not a dict"); continue
        nid = n.get("id")
        if not nid or not isinstance(nid, str):
            errs.append(f"nodes[{i}] missing string id")
        elif nid in ids:
            errs.append(f"nodes[{i}] duplicate id {nid!r}")
        else:
            ids.add(nid)
        if len(n.get("label", "")) > MAX_LABEL_CHARS:
            errs.append(f"nodes[{i}].label > {MAX_LABEL_CHARS} chars")
        if len(n.get("sublabel", "")) > MAX_SUBLABEL_CHARS:
            errs.append(f"nodes[{i}].sublabel > {MAX_SUBLABEL_CHARS} chars")
        if n.get("shape") not in SHAPES:
            errs.append(f"nodes[{i}].shape must be one of {SHAPES}")
        if n.get("role") not in ROLES:
            errs.append(f"nodes[{i}].role must be one of {ROLES}")

    edges = spec.get("edges") or []
    if not isinstance(edges, list):
        errs.append("edges must be a list")
    elif len(edges) > MAX_EDGES:
        errs.append(f"too many edges: {len(edges)} > {MAX_EDGES}")
    for i, e in enumerate(edges if isinstance(edges, list) else []):
        if not isinstance(e, dict):
            errs.append(f"edges[{i}] is not a dict"); continue
        src, dst = e.get("from"), e.get("to")
        if src not in ids:
            errs.append(f"edges[{i}].from = {src!r} not a node id")
        if dst not in ids:
            errs.append(f"edges[{i}].to = {dst!r} not a node id")
        if e.get("style") not in EDGE_STYLES:
            errs.append(f"edges[{i}].style must be one of {EDGE_STYLES}")
        if len(e.get("label", "")) > MAX_EDGE_LABEL_CHARS:
            errs.append(f"edges[{i}].label > {MAX_EDGE_LABEL_CHARS} chars")

    beats = spec.get("narration_beats") or []
    if not isinstance(beats, list) or not beats:
        errs.append("narration_beats must be a non-empty list")
    elif len(beats) > MAX_BEATS:
        errs.append(f"too many beats: {len(beats)} > {MAX_BEATS}")
    for i, b in enumerate(beats if isinstance(beats, list) else []):
        if not isinstance(b, dict):
            errs.append(f"narration_beats[{i}] is not a dict"); continue
        txt = (b.get("text") or "").strip()
        if not txt:
            errs.append(f"narration_beats[{i}] missing text")
        elif len(txt.split()) > MAX_NARRATION_WORDS:
            errs.append(f"narration_beats[{i}] has {len(txt.split())} words > {MAX_NARRATION_WORDS}")
        for nid in b.get("highlight_nodes") or []:
            if nid not in ids:
                errs.append(f"narration_beats[{i}] highlights unknown node {nid!r}")
        for pair in b.get("highlight_edges") or []:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                errs.append(f"narration_beats[{i}] highlight_edges entry must be [from, to]")
                continue
            if pair[0] not in ids or pair[1] not in ids:
                errs.append(f"narration_beats[{i}] highlights unknown edge {pair!r}")

    return errs


def stage_spec(spec: dict[str, Any], remotion_public_dir: Path, slug: str) -> Path:
    """Write the spec JSON into the Remotion project's public/generated/diagram/<slug>/
    directory so the composition can load it via staticFile(). Returns the file path."""
    out_dir = remotion_public_dir / "generated" / "diagram" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "spec.json"
    path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
