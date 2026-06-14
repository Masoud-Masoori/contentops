import React from "react";
import { Composition } from "remotion";
import { NewsRecapVideo, NEWS_RECAP_DEFAULT_PROPS } from "./NewsRecapVideo";
import { CoverCard, COVER_DEFAULT_PROPS } from "./CoverCard";
import { DiagramExplainerVideo, DIAGRAM_EXPLAINER_DEFAULT_PROPS } from "./DiagramExplainerVideo";

/**
 * Remotion composition registry — 3-pipeline edition (2026-05-30 cleanup).
 *
 * Only three compositions are registered. The OpenAISecurityExplainer / Gold /
 * GrowingDiagram / LinkedInArchitecture comps were deleted in this session:
 * they backed pipelines the operator retired or never used (rated 0/10).
 *
 *   NewsRecapVideo            news + edu shorts                 -> make_news_video.py
 *   DiagramExplainerVideo     animated concept-explainer        -> make_diagram_video.py
 *   CoverCard (3 aspects)     cover/thumbnail STILL renders     -> make_cover.py
 */
export const RemotionRoot: React.FC = () => (
  <>
    {/* News / education short — real Ken-Burns b-roll + recap card + voiceover. */}
    <Composition
      id="NewsRecapVideo"
      component={NewsRecapVideo}
      durationInFrames={1200}
      fps={30}
      width={1080}
      height={1920}
      defaultProps={NEWS_RECAP_DEFAULT_PROPS}
      calculateMetadata={({ props }) => {
        const hint = (props as any)._durationInFrames;
        if (typeof hint === "number" && hint > 30) return { durationInFrames: hint };
        return { durationInFrames: 1200 };
      }}
    />

    {/* Animated concept-explainer — dagre layout + Opus spec + beat-driven reveals.
        Replaces the 0/10 stock-b-roll path for education topics (RAG, embeddings, etc). */}
    <Composition
      id="DiagramExplainerVideo"
      component={DiagramExplainerVideo}
      durationInFrames={1200}
      fps={30}
      width={1080}
      height={1920}
      defaultProps={DIAGRAM_EXPLAINER_DEFAULT_PROPS}
      calculateMetadata={({ props }) => {
        const hint = (props as any)._durationInFrames;
        if (typeof hint === "number" && hint > 30) return { durationInFrames: hint };
        return { durationInFrames: 1200 };
      }}
    />

    {/* Cover / thumbnail — STILL renders at 9:16 / 1:1 / 16:9.
        SisterProject cutout + fluffy thought-cloud title + Your Brand brand. */}
    <Composition id="Cover9x16" component={CoverCard} durationInFrames={1} fps={30}
      width={1080} height={1920} defaultProps={COVER_DEFAULT_PROPS} />
    <Composition id="Cover1x1" component={CoverCard} durationInFrames={1} fps={30}
      width={1080} height={1080} defaultProps={COVER_DEFAULT_PROPS} />
    <Composition id="Cover16x9" component={CoverCard} durationInFrames={1} fps={30}
      width={1920} height={1080} defaultProps={COVER_DEFAULT_PROPS} />
  </>
);
