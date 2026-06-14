"""Skill / MCP / Pipeline registry — the menu the agent picks from.

Every entry has:
  - id           : canonical key
  - kind         : "skill" | "mcp" | "pipeline" | "tts" | "renderer" | "llm"
  - capabilities : list of tags ("design_layout", "voice_clone", "video_render", ...)
  - cost_class   : "free" | "subscription" | "metered"
  - quality_tier : 1 (premium) | 2 (good) | 3 (fallback)
  - prefer_when  : human-readable hints on when to pick this
  - module       : python module path or external invocation

Registry is HAND-CURATED — we don't auto-discover. Add entries here when you
add a new pipeline / tool. The agent's router reads this + memory.jsonl
outcomes to pick the best tool for each task.
"""
from __future__ import annotations

from typing import Any


REGISTRY: list[dict[str, Any]] = [
    # ─── Renderers ────────────────────────────────────────────────────────
    # 2026-05-30: REMOVED `remotion_linkedin_arch` (make_remotion_infographic.py) and
    # `pillow_white_bg` (make_infographic_video.py). They produced the 0/10
    # "PowerPoint" infographics into outputs/remotion_infographics that the operator
    # kept deleting and that kept regenerating from this agentic loop. The good
    # renderer is news_recap below (real b-roll + voice + recap, QA-gated).
    {
        "id": "news_recap",
        "kind": "renderer",
        "capabilities": ["motion_diagram", "vertical_9x16", "tiktok_format",
                         "viral_short_form", "real_broll", "remotion_existing",
                         "sectioned_panels"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "DEFAULT for news + education short-form: real Pexels b-roll + "
                       "Ken-Burns + recap card + female voice + content QA gate",
        "module": "scripts/make_news_video.py",
        "command_template": ".venv/Scripts/python.exe scripts/make_news_video.py "
                            "--topic {topic!r} --mode {mode}",
    },
    {
        # 2026-05-30 (cleanup): replaced growing_diagram_v2 — operator rated it
        # 0/10 on concept-explainer content (random b-roll, no actual diagram of
        # the concept). diagram_explainer is the locked replacement: Opus 4.6
        # designs a concrete node/edge spec, dagre lays it out, Remotion reveals
        # nodes as SisterProject narrates them. See contentops/diagram_engine.py.
        "id": "diagram_explainer",
        "kind": "renderer",
        "capabilities": ["concept_explainer", "animated_diagram", "vertical_9x16",
                         "tiktok_format", "viral_short_form", "education",
                         "dagre_layout", "opus_authored_spec"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "concept/education videos (RAG, embeddings, attention) where the "
                       "DIAGRAM IS the content — not news; use news_recap for news",
        "module": "scripts/make_diagram_video.py",
        "command_template": ".venv/Scripts/python.exe scripts/make_diagram_video.py "
                            "--topic {topic!r}",
    },

    # ─── TTS engines ──────────────────────────────────────────────────────
    {
        "id": "f5_tts_sisterproject_clone",
        "kind": "tts",
        "capabilities": ["voice_clone", "natural_voice", "cuda_gpu",
                         "sisterproject_brand_voice"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "SisterProject brand voice required; quality > speed; GPU available",
        "module": "services/f5_tts (http://localhost:9101)",
    },
    {
        "id": "edge_tts_ava",
        "kind": "tts",
        "capabilities": ["natural_voice", "cloud_free", "fast", "multilingual"],
        "cost_class": "free",
        "quality_tier": 2,
        "prefer_when": "speed > sisterproject-specific voice; F5-TTS unavailable",
        "module": "edge_tts (cloud Microsoft)",
    },
    {
        "id": "windows_sapi",
        "kind": "tts",
        "capabilities": ["offline", "deterministic", "robotic"],
        "cost_class": "free",
        "quality_tier": 3,
        "prefer_when": "last resort — both F5 + edge unavailable; offline-only",
        "module": "System.Speech (PowerShell)",
    },
    {
        "id": "elevenlabs_v3",
        "kind": "tts",
        "capabilities": ["voice_clone", "premium_voice", "metered_cost"],
        "cost_class": "metered",
        "quality_tier": 1,
        "prefer_when": "F5-TTS quality insufficient AND budget approved per render",
        "module": "ELEVENLABS_API_KEY adapter",
    },

    # ─── LLMs for planning / spec generation ──────────────────────────────
    {
        "id": "claude_opus_46",
        "kind": "llm",
        "capabilities": ["high_reasoning", "creative_writing", "design_judgement",
                         "long_context", "structured_output"],
        "cost_class": "subscription",
        "quality_tier": 1,
        "prefer_when": "nuanced design decisions; novel topics; spec validation; "
                       "brand voice critical",
        "module": "claude_code_cli (via OAuth)",
    },
    {
        "id": "gemini_25_flash",
        "kind": "llm",
        "capabilities": ["fast", "structured_output", "diagram_planning"],
        "cost_class": "free",
        "quality_tier": 2,
        "prefer_when": "Opus OAuth expired; fast iteration; diagram spec generation",
        "module": "openai-compat (GEMINI_API_KEY)",
    },
    {
        "id": "qwen3_8b_local",
        "kind": "llm",
        "capabilities": ["offline", "free", "deterministic"],
        "cost_class": "free",
        "quality_tier": 3,
        "prefer_when": "offline mode; bulk mechanical tasks; fallback",
        "module": "llama-server :8080",
    },

    # ─── MCPs (when connected) ────────────────────────────────────────────
    {
        "id": "magic_21st_components",
        "kind": "mcp",
        "capabilities": ["react_components", "design_inspiration", "tailwind_ready"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "need a polished React component (card, button, hero) — "
                       "import from 21st.dev curated library",
        "module": "mcp__magic__21st_magic_component_builder",
    },
    {
        "id": "figma_design",
        "kind": "mcp",
        "capabilities": ["design_tokens", "figma_export", "brand_consistency"],
        "cost_class": "subscription",
        "quality_tier": 1,
        "prefer_when": "brand-consistent design tokens required; have Figma library",
        "module": "mcp__Figma__*",
    },
    {
        "id": "canva_design",
        "kind": "mcp",
        "capabilities": ["template_design", "brand_kit", "presentation_layouts"],
        "cost_class": "subscription",
        "quality_tier": 1,
        "prefer_when": "use Canva brand kit; bulk template-based posts",
        "module": "mcp__a3078538*__*",
    },

    # ─── Skills (reusable playbooks) ──────────────────────────────────────
    {
        "id": "brand_voice_enforcement",
        "kind": "skill",
        "capabilities": ["caption_quality", "brand_compliance", "tone_check"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "every caption / DM / public-facing text — gates output",
        "module": "Skill: brand-voice:brand-voice-enforcement",
    },
    {
        "id": "video_qa",
        "kind": "skill",
        "capabilities": ["visual_check", "brightness_check", "duration_check"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "after every render — pre-flight before approval",
        "module": "Skill: video-qa",
    },
    {
        "id": "scriptwriting_shortform",
        "kind": "skill",
        "capabilities": ["hook_writing", "shortform_structure", "viral_patterns"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "narration script needs viral hooks (≤60s posts)",
        "module": "Skill: scriptwriting-shortform",
    },
    {
        "id": "edit_choreography",
        "kind": "skill",
        "capabilities": ["beat_mapping", "scene_timing", "edit_rhythm"],
        "cost_class": "free",
        "quality_tier": 1,
        "prefer_when": "long-form (>30s) video pacing decisions",
        "module": "Skill: edit-choreography",
    },
]


# ─── Helpers ────────────────────────────────────────────────────────────────

def get_capability_match(required_caps: list[str], kind: str | None = None) -> list[dict]:
    """Return registry entries (sorted by quality_tier) matching ALL required caps."""
    needed = set(required_caps)
    matches = []
    for entry in REGISTRY:
        if kind and entry["kind"] != kind:
            continue
        if needed.issubset(set(entry["capabilities"])):
            matches.append(entry)
    matches.sort(key=lambda e: e["quality_tier"])
    return matches


def get_by_id(id_: str) -> dict | None:
    for entry in REGISTRY:
        if entry["id"] == id_:
            return entry
    return None


def list_by_kind(kind: str) -> list[dict]:
    return sorted([e for e in REGISTRY if e["kind"] == kind],
                  key=lambda x: x["quality_tier"])
