"""Voiceover synthesis — the only surviving module of the original
animated-infographic package.

2026-05-30 cleanup: the LinkedIn-style infographic renderer (`render.py`,
`spec.py`, `structure.py`, `llm_planner.py`, `social_payload.py`, `marketing.py`)
was retired after the operator rated its output 0/10. The replacement for the
education lane lives at contentops/diagram_engine.py + DiagramExplainerVideo.tsx.

`voiceover.synth_voiceover` is kept because it's the single shared voice path
across all three active pipelines (news_recap, diagram_explainer, cover).
"""
from .voiceover import synth_voiceover

__all__ = ["synth_voiceover"]
