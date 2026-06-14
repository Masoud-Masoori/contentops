"""Harvest rubric — what we look for when learning from a creator.

This file is intentionally editable. When you update it, the next harvest run
will use your new rubric for pattern extraction. The goal is to encode YOUR
aesthetic taste so the pattern extractor doesn't just report generic stuff
like "uses AI video" — it reports the specific things that matter to your
brand.

Each rubric item becomes a field in the extracted pattern JSON, with LLM
instructions to fill it in. Keep descriptions tight (one sentence each).
"""

# --- VISION STRATEGY ----------------------------------------------------
# Which analyzer should we use for visual frames?
#
#   "claude_cli" = invoke `claude -p` subprocess (uses your Max subscription,
#                  no per-token billing). Highest quality, subscription-metered.
#   "local_vlm"  = download Qwen2-VL-7B GGUF (~8GB) and run via llama-server
#                  mmproj. Free, slow (~15s/frame), best privacy.
#   "claude_api" = Claude Sonnet via direct Anthropic API (~$0.003/frame).
#                  Requires ANTHROPIC_API_KEY — separately billed from Max.
#   "none"       = skip visual analysis, rely on transcript + caption only.
#
# Default: claude_cli because user has Max subscription and this is the
# cheapest+highest-quality option for their setup.
VISION_STRATEGY = "claude_cli"


# --- FRAME SAMPLING -----------------------------------------------------
# How many frames to analyze per video. More = better visual coverage, slower.
FRAMES_PER_VIDEO = 6   # even spacing across the clip, e.g. at 14% / 28% / 43% / ... / 100%


# --- VISUAL PATTERN RUBRIC ----------------------------------------------
# Questions the vision model answers for each frame (or across frames).
# Keep these tight — each becomes an LLM prompt line.
VISUAL_RUBRIC = {
    "visual_archetype": (
        "Classify the visual archetype in one label from: "
        "dreamcore | cinematic_realism | surreal_collage | product_studio | "
        "character_driven | motion_graphic | photorealistic_human | sci_fi_render | other"
    ),
    "color_grade": (
        "One-word description of the color grade: warm | cool | neutral | teal_orange | "
        "monochrome | high_saturation | desaturated"
    ),
    "composition": (
        "Primary composition: centered_subject | rule_of_thirds | symmetric | "
        "leading_lines | extreme_closeup | wide_landscape | overhead"
    ),
    "camera_motion": (
        "Implied camera motion across frames: static | slow_push | orbit | whip_pan | "
        "dolly | handheld | dramatic_zoom | none"
    ),
    "lighting": (
        "Lighting quality: soft_diffused | hard_directional | volumetric | "
        "rim_lit | silhouette | flat | golden_hour | neon"
    ),
    "likely_engine": (
        "Best guess at which AI video engine produced this: "
        "veo3 | sora | kling | runway_gen3 | pika | ltx | higgsfield | midjourney_video | seedance | unknown"
    ),
    "transferable_prompt": (
        "Write a 30-word scene prompt that could reproduce this visual style "
        "for a DIFFERENT topic. No proper nouns from the source."
    ),
}


# --- AUDIO/VOICE RUBRIC -------------------------------------------------
# Questions the text LLM answers from the transcript + segments.
AUDIO_RUBRIC = {
    "voice_persona": (
        "Describe the narrator voice in 5 words: e.g. 'calm_male_authoritative_slow' or "
        "'energetic_female_gen_z_fast'"
    ),
    "pacing_wpm": (
        "Estimate words-per-minute from segment timestamps. "
        "Return just an integer."
    ),
    "hook_technique": (
        "First-5-seconds technique: shocking_claim | question | direct_address | "
        "statement_reveal | ambient_silence_then_hit | number_stat"
    ),
    "breath_pauses": (
        "Does the narrator use intentional breath pauses between sentences? yes | no | mostly"
    ),
    "cta_style": (
        "How does the video end / what does it ask? follow | comment | save | "
        "question_to_viewer | cliffhanger | no_cta"
    ),
    "transferable_voice_brief": (
        "Write a 2-sentence TTS brief (voice, emotion, pacing) we could hand "
        "to ElevenLabs/XTTS to reproduce this delivery for a different script."
    ),
}


# --- SCENE-VOICE SYNC RUBRIC --------------------------------------------
# What we analyze across the two layers (transcript timestamps vs frame changes).
SYNC_RUBRIC = {
    "beat_to_cut_ratio": (
        "From transcript segment timestamps and frame sampling: estimate the ratio "
        "of narration beats to scene changes. Return 'one_cut_per_beat' | 'multi_cuts_per_beat' | "
        "'one_cut_per_many_beats' | 'ambient_no_clear_sync'"
    ),
    "emphasis_match": (
        "Are visual shifts timed to emphasize specific words (proper nouns, stats, surprises)? "
        "high | medium | low"
    ),
    "transferable_sync_rule": (
        "Write one sentence describing the sync rule a different creator could copy."
    ),
}


# --- OVERALL TAKEAWAY ---------------------------------------------------
# The one-sentence summary we store alongside each harvested pattern.
# The LLM is asked to fill this as the final field.
OVERALL_FIELD = (
    "In one sentence, what is the transferable creative move in this reel that "
    "we should copy into our own content?"
)
