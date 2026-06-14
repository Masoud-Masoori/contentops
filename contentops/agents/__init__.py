"""ContentOps connected pipeline — typed event contracts + agents.

Replaces the produce.py "subprocess + markdown brief" pattern with a typed
event bus. Every stage emits a Pydantic event; the next stage subscribes.
The bus persists every event to data/pipeline_runs/<script_id>/events.jsonl
so any video can be replayed from any stage.

Why: today's pipeline has 6+ stages that re-decide everything from scratch
because there is no contract between them. Result: the design intelligence
in scene_design.py reaches one render path but not the other, and the
text_card fallback fires whenever fetch_beat_asset() can't find an exact
Pexels match — even when wan2gp_prompt is sitting unused on the same beat.

Stages, in order:
  Researcher → ScenarioWriter → SceneDirector → AssetSourcer →
  RelevanceGate → VoiceDirector → AvatarDirector → SubtitleStylist →
  Compositor → QAReviewer → ApprovalQueue

The RelevanceGate is the linchpin: it scores voice↔visual coherence per
beat and routes failing beats back to AssetSourcer with a different strategy
before the renderer ever sees them.
"""
from .events import (
    Beat,
    PipelineEvent,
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
    QAIssue,
    QAReportReady,
    ApprovalQueued,
    EVENT_TYPES,
    event_from_dict,
)

__all__ = [
    "Beat",
    "PipelineEvent",
    "NewsItemSelected",
    "ResearchCompleted",
    "ScriptGenerated",
    "ScenePlanReady",
    "AssetsReady",
    "BeatRequiresRetry",
    "RelevanceGatePass",
    "VoiceReady",
    "AvatarReady",
    "SubtitlesReady",
    "DraftRendered",
    "QAIssue",
    "QAReportReady",
    "ApprovalQueued",
    "EVENT_TYPES",
    "event_from_dict",
]
