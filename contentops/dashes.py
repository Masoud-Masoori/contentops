"""dashes.py — strip em-dashes from ALL audience-facing text.

Operator HARD rule (2026-06-03): NO em-dash ANYWHERE the audience can see it —
captions, titles, subtitles, on-screen overlays, hashtags. Em-dashes (— ― –) are a
well-known AI-generated-content tell and the operator does not want them on the brand.

Replacement policy (reads human, never an em-dash):
  • digit range  '4–10'        -> '4-10'   (hyphen)
  • spaced dash  'fix it — but' -> 'fix it, but'   (comma = natural clause join)
  • leftover/unspaced 'a—b'     -> 'a-b'   (hyphen)

Apply at every text chokepoint: caption build (publish_now) and spec pre-render
(make_diagram_video / make_news_video) so neither the post text nor the burned-in
subtitles/titles can carry an em-dash.
"""
from __future__ import annotations

import re

# em-dash, horizontal bar, en-dash, figure dash, two/three-em dashes
_DASH_CLASS = r"[—―–‒⸺⸻]"


def strip_emdash(text):
    """Return `text` with every em/en/figure dash replaced (comma or hyphen).
    Non-strings pass through unchanged."""
    if not isinstance(text, str) or not text:
        return text
    # 1. numeric ranges -> hyphen (4–10 -> 4-10)
    text = re.sub(r"(?<=\d)\s*" + _DASH_CLASS + r"\s*(?=\d)", "-", text)
    # 2. spaced dash (clause joiner) -> comma + single space
    text = re.sub(r"\s+" + _DASH_CLASS + r"\s+", ", ", text)
    # 3. any leftover (unspaced word—word) -> hyphen
    text = re.sub(_DASH_CLASS, "-", text)
    # 4. tidy artifacts
    text = re.sub(r"\s+,", ",", text)      # " ," -> ","
    text = re.sub(r",\s*,", ",", text)      # ",," -> ","
    return text


def strip_emdash_deep(obj):
    """Recursively strip em-dashes from every string inside a dict / list / str
    structure (e.g. a whole DiagramSpec: title, hook, narration_beats, cta, node
    labels). Returns a new structure; non-text leaves pass through."""
    if isinstance(obj, str):
        return strip_emdash(obj)
    if isinstance(obj, list):
        return [strip_emdash_deep(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(strip_emdash_deep(x) for x in obj)
    if isinstance(obj, dict):
        return {k: strip_emdash_deep(v) for k, v in obj.items()}
    return obj
