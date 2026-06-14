"""Typed event contracts for the ContentOps connected pipeline.

Every stage in the rebuild pipeline emits one of these events to the bus.
The next stage subscribes and acts. events.jsonl persisted under
data/pipeline_runs/<script_id>/ is the audit trail and replay source.

Why typed: today produce.py hands a markdown blob to Claude CLI as one big
subprocess. There is no contract between scriptwriter, scene-designer,
asset-fetcher, voice, avatar, subtitle, compositor. So when the rendered
video shows a topic-keyword card instead of a relevant scene, no one stage
"owns" the failure. With these contracts, every transition is a typed
hand-off, every decision is auditable, and the RelevanceGate can reject
specifically the beat that's wrong rather than abandoning the whole video.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ─── Core domain object ─────────────────────────────────────────────────────

class Beat(BaseModel):
    """A single beat (scene) of a short-form video. Mutable — each agent
    enriches its fields. Identity is `id` + the event's correlation_id."""
    id: str
    index: int
    voiceover: str
    t_start: float
    t_end: float

    # Filled by ScenarioWriter (today: brief.json sections)
    scene_type: Optional[str] = None  # hook | evidence | entity_headshot | data_viz | ambient_broll | reaction | cta_terminal | avatar_sisterproject
    b_roll_query: Optional[str] = None
    wan2gp_prompt: Optional[str] = None
    entity: Optional[str] = None  # primary entity name if scene_type is entity_*

    # Filled by SceneDirector (calls scene_design.design_for_beat)
    design: Optional[dict[str, Any]] = None
    asset_strategy: Optional[
        Literal[
            "entity_headshot",
            "entity_logo",
            "data_viz",
            "wan2gp",
            "ltx",
            "pexels",
            "text_card",
            "avatar_only",
        ]
    ] = None

    # Filled by AssetSourcer
    asset_path: Optional[str] = None
    asset_source: Optional[str] = None  # "pexels" | "wan2gp" | "ltx" | "entity_cast" | "text_card" | "data_viz"
    asset_caption: Optional[str] = None  # vision-model description OR the prompt that generated it
    candidate_score: Optional[float] = None  # source's own confidence (e.g. Pexels rank)

    # Filled by RelevanceGate
    relevance_score: Optional[float] = None
    relevance_passed: Optional[bool] = None
    relevance_reasoning: Optional[str] = None

    # Retry bookkeeping (RelevanceGate increments before emitting BeatRequiresRetry)
    retry_count: int = 0
    failed_strategies: list[str] = Field(default_factory=list)


# ─── Base event ─────────────────────────────────────────────────────────────

class PipelineEvent(BaseModel):
    """Common envelope. correlation_id links all events for one video render."""
    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    correlation_id: str  # one per video — set by orchestrator at NewsItemSelected
    script_id: int
    timestamp: float = Field(default_factory=time.time)
    emitter: str  # agent name


# ─── Stage events ───────────────────────────────────────────────────────────

class NewsItemSelected(PipelineEvent):
    event_type: Literal["NewsItemSelected"] = "NewsItemSelected"
    item_id: int
    title: str
    url: str
    niche: str
    score: float


class ResearchCompleted(PipelineEvent):
    event_type: Literal["ResearchCompleted"] = "ResearchCompleted"
    summary: str
    citations: list[str]
    angles: list[str]
    entities: list[str] = Field(default_factory=list)  # extracted from research
    facts: list[dict[str, Any]] = Field(default_factory=list)  # [{claim, value, source_idx}]


class ScriptGenerated(PipelineEvent):
    event_type: Literal["ScriptGenerated"] = "ScriptGenerated"
    hook: str
    body: str
    cta: str
    caption: str
    hashtags: list[str]
    sections: list[dict[str, Any]]  # raw script sections from scripts.py
    target_duration_s: int = 45


class ScenePlanReady(PipelineEvent):
    event_type: Literal["ScenePlanReady"] = "ScenePlanReady"
    beats: list[Beat]


class AssetsReady(PipelineEvent):
    event_type: Literal["AssetsReady"] = "AssetsReady"
    beats: list[Beat]


class BeatRequiresRetry(PipelineEvent):
    """Emitted by RelevanceGate when a beat scores below threshold. Routed
    back to AssetSourcer which tries `next_strategy`. Retry count capped at
    RELEVANCE_MAX_RETRIES — past that, beat ships as-is and QAReviewer flags it."""
    event_type: Literal["BeatRequiresRetry"] = "BeatRequiresRetry"
    beat_id: str
    failed_strategy: str
    next_strategy: Optional[str] = None
    reason: str
    relevance_score: float


class RelevanceGatePass(PipelineEvent):
    """All beats cleared the threshold. Pipeline proceeds to VoiceDirector."""
    event_type: Literal["RelevanceGatePass"] = "RelevanceGatePass"
    beats: list[Beat]
    avg_score: float
    min_score: float


class VoiceReady(PipelineEvent):
    event_type: Literal["VoiceReady"] = "VoiceReady"
    wav_path: str
    words: list[dict[str, Any]]  # [{word, t_start, t_end}, ...] from Whisper
    duration_s: float
    voice_engine: str  # f5_tts | edge_tts | xtts | elevenlabs


class AvatarReady(PipelineEvent):
    event_type: Literal["AvatarReady"] = "AvatarReady"
    clips: list[dict[str, Any]]  # [{beat_id, mp4_path, lipsync_delta_ms}, ...]
    engine: str  # sadtalker | wav2lip | heygem


class SubtitlesReady(PipelineEvent):
    event_type: Literal["SubtitlesReady"] = "SubtitlesReady"
    ass_path: str
    highlight_words: list[str]  # words to color-pop (entity names, key numbers)
    style_id: str  # hormozi | glassy | minimal | kinetic | cinematic


class DraftRendered(PipelineEvent):
    event_type: Literal["DraftRendered"] = "DraftRendered"
    mp4_path: str
    duration_s: float
    file_size_bytes: int


class QAIssue(BaseModel):
    severity: Literal["critical", "warning", "info"]
    category: Literal["lipsync", "subtitle", "relevance", "pacing", "audio", "framing"]
    beat_id: Optional[str] = None
    description: str
    auto_fixable: bool = False


class QAReportReady(PipelineEvent):
    event_type: Literal["QAReportReady"] = "QAReportReady"
    passed: bool
    score: float  # overall 0..1
    issues: list[QAIssue]


class ApprovalQueued(PipelineEvent):
    event_type: Literal["ApprovalQueued"] = "ApprovalQueued"
    mp4_path: str
    qa_score: float
    queued_at: float


# ─── Helpers ────────────────────────────────────────────────────────────────

EVENT_TYPES: dict[str, type[PipelineEvent]] = {
    cls.model_fields["event_type"].default: cls
    for cls in [
        NewsItemSelected,
        ResearchCompleted,
        ScriptGenerated,
        ScenePlanReady,
        AssetsReady,
        BeatRequiresRetry,
        RelevanceGatePass,
        VoiceReady,
        AvatarReady,
        SubtitlesReady,
        DraftRendered,
        QAReportReady,
        ApprovalQueued,
    ]
}


def event_from_dict(d: dict[str, Any]) -> PipelineEvent:
    """Replay-from-JSONL helper: reconstruct a typed event from its JSON form."""
    et = d.get("event_type")
    if et not in EVENT_TYPES:
        raise ValueError(f"Unknown event_type: {et!r}")
    return EVENT_TYPES[et].model_validate(d)
