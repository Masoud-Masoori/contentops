"""Niche profiles — the per-niche filter that keeps prompts on-concept (2026-06-04).

Operator: "filter the prompt based on the niche so it's closer to the concept, not
random." Pattern proven by the youtube-shorts-pipeline (per-niche YAML drives tone,
pacing, hook patterns + a NICHE VISUAL VOCABULARY) and our own skills.

Each profile is extracted/credited from the on-disk skills (which can't run inside
the autonomous pipeline) so a reasoning model can USE that craft at render time:
  - scriptwriting-shortform   -> hook archetypes, WPM/word budget, forbidden phrases
  - viral-faceless-edu-lanes  -> lane framing (news/education)
  - scene-generation          -> concrete filmable visual vocabulary
  - system-design-explainer-lanes -> CS-concept structure

build_*  functions in prompt_craft.py read these to assemble the prompt.
"""
from __future__ import annotations

# Concrete, filmable AI/CS visual nouns a stock library actually has. The story
# LLM picks each beat's b-roll from THIS list (per niche) so visuals stay on-field.
_AI_VISUALS = [
    "data center server room", "glowing server racks close up", "computer chip macro",
    "circuit board macro", "code on a screen", "developer typing on laptop",
    "ai chatbot interface on phone", "neural network animation", "robot arm in a lab",
    "humanoid robot walking", "gpu hardware close up", "fiber optic data cables",
]
_CS_VISUALS = [
    "code on a screen", "terminal commands scrolling", "server room",
    "network switch blinking", "database server", "developer at multiple monitors",
    "circuit board macro", "data flowing animation", "cloud infrastructure diagram",
]
# Words that match the WRONG stock footage — never let these into a query.
AMBIGUOUS_VISUAL_TERMS = (
    "rack", "racks", "spark", "platform", "factory", "warehouse", "storage",
    "shelf", "shelving", "stack", "cloud nine", "web",
)

# Hook archetypes (scriptwriting-shortform §3) — the LLM picks ONE per video.
_HOOKS = (
    "curiosity_gap: imply a missing piece — 'The real reason {X} {outcome} isn't {assumed}.'",
    "contrarian: state the consensus in 4 words, then demolish it with ONE example.",
    "stat_shock: lead with a number that violates intuition — '{stat} of {group} {fact}.'",
    "results_first: open with the end-state proof — '{number} in {timeframe}. Here's the move.'",
    "mistake: name the mistake the viewer makes NOW — 'If you {action}, you're {losing}.'",
)
_BANNED_OPENERS = ("hey", "so", "today", "welcome", "in this video", "let's talk about",
                   "thanks for watching", "have you ever")

PROFILES: dict[str, dict] = {
    "ai_news": {
        "label": "AI / breaking-tech NEWS",
        "field": "Artificial Intelligence & the companies/products shaping it",
        "tone": "informed, confident, slightly opinionated, conversational — a sharp analyst",
        "pacing": "fast, dense with real facts, no filler, dramatic build then reveal",
        "wpm": 165, "word_budget": (70, 110),
        "structure": "hook -> the key fact/number -> why it matters -> what's next",
        "visual_vocab": _AI_VISUALS,
        "hooks": _HOOKS,
        "entities_hint": "the SPECIFIC model, lab, chip, or person in the research "
                         "(OpenAI, Anthropic, GPT-5.5, Gemini, Nvidia, Blackwell, ...)",
    },
    "ai_education": {
        "label": "AI concept EXPLAINER",
        "field": "Artificial Intelligence / Machine Learning concepts",
        "tone": "clear, warm teacher (3Blue1Brown clarity) with a strong hook",
        "pacing": "one idea per beat, a concrete analogy, no jargon dumps",
        "wpm": 160, "word_budget": (80, 130),
        "structure": "hook -> what it is -> how it works (one mechanism + analogy) -> why it matters",
        "visual_vocab": _AI_VISUALS,
        "hooks": _HOOKS,
        "entities_hint": "the SPECIFIC technique/component being taught "
                         "(embeddings, attention, RAG retriever, vector index, ...)",
    },
    "cs_concept": {
        "label": "Computer-Science concept EXPLAINER",
        "field": "Computer Science / software systems",
        "tone": "precise senior-engineer explaining to a smart junior",
        "pacing": "step-by-step, name the real mechanism, correct technical terms",
        "wpm": 160, "word_budget": (80, 130),
        "structure": "hook -> the problem -> the mechanism step by step -> the takeaway",
        "visual_vocab": _CS_VISUALS,
        "hooks": _HOOKS,
        "entities_hint": "the SPECIFIC system/component (load balancer, B-tree, TCP handshake, ...)",
    },
}

# Map the pipeline's mode/topic to a niche profile.
def profile_for(mode: str = "news", topic: str = "") -> dict:
    t = (topic or "").lower()
    if mode == "education":
        # CS-systems concepts vs AI/ML concepts
        if any(k in t for k in ("database", "network", "tcp", "server", "distributed",
                                "algorithm", "data structure", "kubernetes", "cache",
                                "compiler", "operating system", "load balanc")):
            return {"id": "cs_concept", **PROFILES["cs_concept"]}
        return {"id": "ai_education", **PROFILES["ai_education"]}
    return {"id": "ai_news", **PROFILES["ai_news"]}


def banned_openers() -> tuple[str, ...]:
    return _BANNED_OPENERS
