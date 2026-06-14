"""End-to-end harvester: IG profile -> reels -> transcripts -> vision -> patterns.

Pipeline per creator handle:
  1. ig_scraper.harvest_handle  -> downloads mp4 + metadata
  2. transcribe.transcribe_video -> Whisper -> transcript.json
  3. vision.analyze_video       -> frames + VLM/Claude -> vision.json
  4. LLM pattern extraction     -> combines caption + transcript + vision
                                   into one pattern.json using the rubric
  5. Aggregates patterns across all harvested videos for the handle into a
     single "creator profile" that the skill_updater.py can consume.

Run via CLI:  python -m contentops harvest-creator rootxdeep
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import ig_scraper, transcribe, vision
from .config.harvest_rubric import (
    AUDIO_RUBRIC,
    OVERALL_FIELD,
    SYNC_RUBRIC,
    VISION_STRATEGY,
)
from .llm import chat_json_fast as chat_json

ROOT = Path(__file__).resolve().parents[1]
PROFILES_DIR = ROOT / "data" / "creator_profiles"


PATTERN_SYSTEM = (
    "You extract reusable creative patterns from a short-form video reel. "
    "Focus on what's TRANSFERABLE to a different topic — patterns we can copy. "
    "Never invent facts the source didn't show."
)


def _build_pattern_prompt(
    caption: str,
    transcript: str,
    vision_summary: dict[str, Any],
    duration: float | None,
) -> str:
    audio_lines = "\n".join(f"  - {k}: {v}" for k, v in AUDIO_RUBRIC.items())
    sync_lines = "\n".join(f"  - {k}: {v}" for k, v in SYNC_RUBRIC.items())

    return f"""A creator's reel — duration ~{duration or '?'}s.

Instagram caption:
<<<
{caption[:1200]}
>>>

Whisper transcript:
<<<
{transcript[:3000] or '[no speech detected]'}
>>>

Visual analysis (pre-computed):
<<<
{json.dumps(vision_summary, indent=2)[:1500]}
>>>

Now fill the following pattern JSON. Answer every field. If a field can't be
answered from the evidence, put null (not an invented guess).

Audio/voice rubric:
{audio_lines}

Scene-voice sync rubric:
{sync_lines}

Overall:
  - overall_transferable: {OVERALL_FIELD}

Respond with a single JSON object containing all audio rubric keys, all sync
rubric keys, and `overall_transferable`. No other keys.
"""


def analyze_one_reel(post_dir: Path, post_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Process one downloaded reel. Returns the combined pattern dict.

    Cached via pattern.json so re-runs are cheap.
    """
    pattern_path = post_dir / "pattern.json"
    if pattern_path.exists():
        return json.loads(pattern_path.read_text(encoding="utf-8"))

    video = ig_scraper.local_video_path(post_dir)
    if video is None:
        return {"error": "no mp4 in post dir"}

    # 1. Transcript (local Whisper)
    transcript = transcribe.transcribe_video(video)

    # 2. Vision (per configured strategy)
    vision_summary = vision.analyze_video(video)

    # 3. Load caption/metadata
    meta = post_meta or ig_scraper.load_post_meta(post_dir) or {}
    caption = ""
    node = meta.get("node", meta)  # instaloader nests under 'node' sometimes
    if isinstance(node, dict):
        edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        if edges:
            caption = edges[0].get("node", {}).get("text", "") or ""
        else:
            caption = node.get("caption", "") or ""
    duration = (node.get("video_duration") if isinstance(node, dict) else None)

    # 4. Ask local LLM to combine into a pattern
    prompt = _build_pattern_prompt(caption, transcript.get("text", ""), vision_summary, duration)
    try:
        audio_sync = chat_json(PATTERN_SYSTEM, prompt, max_tokens=1500, temperature=0.2)
    except Exception as e:
        audio_sync = {"error": f"{type(e).__name__}: {e}"}

    combined = {
        "shortcode": post_dir.name,
        "url": f"https://www.instagram.com/p/{post_dir.name}/",
        "handle": post_dir.parent.name,
        "duration_sec": duration,
        "caption": caption[:800],
        "transcript_excerpt": transcript.get("text", "")[:500],
        "vision": vision_summary,
        "audio_sync_pattern": audio_sync,
    }
    pattern_path.write_text(json.dumps(combined, indent=2, ensure_ascii=False), encoding="utf-8")
    return combined


def harvest_creator(handle: str, max_posts: int = 12) -> dict[str, Any]:
    """Full harvest: scrape + analyze all new reels, aggregate into creator profile."""
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)

    # 1. IG scrape (downloads new reels only)
    new_posts = ig_scraper.harvest_handle(handle, max_posts=max_posts)

    # 2. Analyze EVERY local post for this handle (not just the new ones) —
    #    cheap because analyze_one_reel is cached.
    patterns: list[dict[str, Any]] = []
    for post_dir in ig_scraper.list_local_posts(handle):
        patterns.append(analyze_one_reel(post_dir))

    # 3. Aggregate profile
    profile = _aggregate_profile(handle, patterns)
    (PROFILES_DIR / f"{handle}.json").write_text(
        json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # 4. AUTO-update skills — learnings flow straight into Claude skills +
    #    SisterProject mirror per SKILLS SYNC RULE. No manual update-skills call needed.
    skills_update: dict[str, Any] = {}
    if patterns:
        try:
            from .skill_updater import update_skills
            skills_update = update_skills([handle])
        except Exception as e:
            skills_update = {"error": f"skill update failed: {type(e).__name__}: {e}"}

    return {
        "handle": handle,
        "newly_downloaded": len(new_posts),
        "total_patterns": len(patterns),
        "vision_strategy": VISION_STRATEGY,
        "profile_path": str(PROFILES_DIR / f"{handle}.json"),
        "skills_updated": skills_update,
    }


def _aggregate_profile(handle: str, patterns: list[dict[str, Any]]) -> dict[str, Any]:
    """Roll up N per-reel patterns into one creator profile.

    We tally mode values across reels for categorical fields, and collect a
    few exemplar prompts/briefs verbatim so the skill_updater can inline them.
    """
    from collections import Counter

    def mode_of(field_path: list[str]) -> Any:
        """Return the most common non-null value across patterns, navigating nested keys."""
        vals = []
        for p in patterns:
            cur: Any = p
            for k in field_path:
                if not isinstance(cur, dict):
                    cur = None
                    break
                cur = cur.get(k)
            if cur is not None and cur != "":
                vals.append(cur if isinstance(cur, (str, int, float)) else json.dumps(cur))
        if not vals:
            return None
        return Counter(vals).most_common(1)[0][0]

    vis_fields = ["visual_archetype", "color_grade", "composition", "camera_motion", "lighting", "likely_engine"]
    audio_fields = ["voice_persona", "hook_technique", "breath_pauses", "cta_style"]
    sync_fields = ["beat_to_cut_ratio", "emphasis_match"]

    profile = {
        "handle": handle,
        "reels_analyzed": len(patterns),
        "dominant_visual": {f: mode_of(["vision", f]) for f in vis_fields},
        "dominant_audio": {f: mode_of(["audio_sync_pattern", f]) for f in audio_fields},
        "dominant_sync": {f: mode_of(["audio_sync_pattern", f]) for f in sync_fields},
        "exemplar_scene_prompts": [
            p["vision"].get("transferable_prompt")
            for p in patterns
            if isinstance(p.get("vision"), dict) and p["vision"].get("transferable_prompt")
        ][:5],
        "exemplar_voice_briefs": [
            p["audio_sync_pattern"].get("transferable_voice_brief")
            for p in patterns
            if isinstance(p.get("audio_sync_pattern"), dict)
            and p["audio_sync_pattern"].get("transferable_voice_brief")
        ][:5],
        "exemplar_sync_rules": [
            p["audio_sync_pattern"].get("transferable_sync_rule")
            for p in patterns
            if isinstance(p.get("audio_sync_pattern"), dict)
            and p["audio_sync_pattern"].get("transferable_sync_rule")
        ][:5],
        "exemplar_overalls": [
            p["audio_sync_pattern"].get("overall_transferable")
            for p in patterns
            if isinstance(p.get("audio_sync_pattern"), dict)
            and p["audio_sync_pattern"].get("overall_transferable")
        ][:5],
    }
    return profile


def load_profile(handle: str) -> dict[str, Any] | None:
    p = PROFILES_DIR / f"{handle}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))
