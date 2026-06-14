/**
 * NewsRecapVideo — hybrid news / breaking-AI short (9:16 vertical).
 *
 * Built 2026-05-30 per NEWS-PIPELINE-HANDOFF.md. The previous abstract
 * node-diagram approach scored 0/10; this is the operator's stated format:
 *   real visuals (source screenshot + logos / hero photos) shown in a
 *   Ken-Burns sequence, ONE spoken beat per visual, ending on a clean white
 *   "why it matters" recap card — all synced to the clean F5 voiceover.
 *
 * LOCKED TEMPLATE (rule: the LLM never designs layout; it only fills props):
 *   layout, palette, fonts, Ken-Burns magnitude, spring config, recap card
 *   styling and the frame budget are fixed here. The orchestrator
 *   (scripts/make_news_video.py) supplies only data via --props.
 *
 * Props (from make_news_video.py):
 *   {
 *     headline: string,
 *     beats: [{ image_url?: string, caption?: string, narration?: string }],
 *     recap: { title: string, bullets: string[] },
 *     audio_url?: string,                       // staticFile("generated/<slug>/narration.wav")
 *     subtitles?: { text, start, end }[],       // frames, audio-relative
 *     brand_footer?: string,
 *     _durationInFrames?: number,
 *   }
 *
 * Reuses the proven sync contract from LinkedInArchitectureVideo:
 *   audio in <Sequence from={15}> (0.5s pre-roll) + subtitle frames shifted
 *   by the same SUBTITLE_AUDIO_OFFSET so captions track the voice.
 */
import React from "react";
import {
  AbsoluteFill,
  Audio,
  Img,
  interpolate,
  OffthreadVideo,
  Sequence,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { loadFont as loadAnton } from "@remotion/google-fonts/Anton";

// ─── Sync contract (identical to LinkedInArchitectureVideo) ───────────────────
const SUBTITLE_AUDIO_OFFSET = 15;

// ─── Brand palette ────────────────────────────────────────────────────────────
const BRAND = {
  gold: "#D4A843",
  teal: "#2DD4BF",
  slate: "#0F1419",
  ink: "#0B0E11",
  paper: "#FFFFFF",
};
const FONT =
  "'Inter', system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
// Anton — the viral all-caps DISPLAY headline font (the eye-catching big text).
const { fontFamily: FONT_DISPLAY } = loadAnton();

// ─── Cross-platform SAFE ZONE (1080×1920) ────────────────────────────────────
// One 9:16 master must survive every platform's UI chrome + crop:
//  • Instagram Reels: right ~12% = action rail (like/comment/share), bottom ~20%
//    = caption/audio/handle, top ~14% reserved; the FEED GRID is a 1:1 center
//    crop (chops the top/bottom ~17% each). TikTok/Shorts are similar.
//  • Keep ALL critical content (branding + captions) inside these margins so it
//    never lands under a platform button or gets cropped off the grid thumbnail.
const SAFE_TOP = 150;     // 7.8% — clears IG/TikTok top chrome AND the grid crop edge
const SAFE_BOTTOM = 400;  // 20.8% — clears caption/audio/handle row
const SAFE_LEFT = 64;     // 5.9%
const SAFE_RIGHT = 140;   // 13% — clears the right action rail (the play/like buttons)
// Top branding badges sit a bit further IN from the corners (operator: bring
// 'AI NEWS' + 'Your Brand' closer together) while staying symmetric.
const BRAND_INSET = 130;

interface Beat {
  image_url?: string | null;
  video_url?: string | null;
  is_video?: boolean;
  image_fit?: "cover" | "contain";
  caption?: string;
  narration?: string;
}
export interface NewsRecapProps {
  headline: string;
  beats: Beat[];
  recap: { title: string; bullets: string[] };
  audio_url?: string;
  subtitles?: { text: string; start: number; end: number }[];
  brand_footer?: string;
  kicker?: string;   // top chip label — "AI NEWS" (news lane) / "HOW IT WORKS" (education)
}

// ─── Glassy, frame-aware subtitle band (reused from LinkedInArchitectureVideo) ─
const Subtitles: React.FC<{
  subs?: { text: string; start: number; end: number }[];
  frame: number;
}> = ({ subs, frame }) => {
  if (!subs || subs.length === 0) return null;
  const f = frame - SUBTITLE_AUDIO_OFFSET;
  const active = subs.find((s) => f >= s.start && f < s.end);
  if (!active) return null;
  return (
    <div
      style={{
        position: "absolute",
        left: 70,
        right: 70,
        bottom: 150,
        display: "flex",
        justifyContent: "center",
        pointerEvents: "none",
      }}
    >
      <div
        style={{
          maxWidth: 940,
          padding: "16px 30px",
          borderRadius: 18,
          background: "rgba(11, 14, 17, 0.62)",
          backdropFilter: "blur(12px)",
          WebkitBackdropFilter: "blur(12px)",
          border: "1px solid rgba(255,255,255,0.16)",
          boxShadow: "0 10px 36px rgba(0,0,0,0.40)",
          color: "#FFFFFF",
          fontFamily: FONT,
          fontWeight: 700,
          fontSize: 40,
          lineHeight: 1.22,
          textAlign: "center",
          textShadow: "0 1px 3px rgba(0,0,0,0.55)",
        }}
      >
        {active.text}
      </div>
    </div>
  );
};

// ─── One news beat: full-bleed Ken-Burns image + caption, OR a headline card ──
const BeatScene: React.FC<{
  beat: Beat;
  index: number;
  durationInFrames: number;
  headline: string;
  kicker: string;
}> = ({ beat, index, durationInFrames, headline, kicker }) => {
  const frame = useCurrentFrame(); // local to this <Sequence>
  const { fps } = useVideoConfig();

  // Ken Burns: alternate zoom-in / zoom-out + a gentle directional pan so no two
  // consecutive beats move the same way. Magnitude is deliberately strong
  // (1.06 -> 1.20) — the prior pipeline's ~8% zoom read as a dead screen.
  const dir = index % 2 === 0 ? 1 : -1;
  const scale = interpolate(frame, [0, durationInFrames], dir === 1 ? [1.06, 1.2] : [1.2, 1.06], {
    extrapolateRight: "clamp",
  });
  const panX = interpolate(frame, [0, durationInFrames], [0, dir * 38], { extrapolateRight: "clamp" });
  const panY = interpolate(frame, [0, durationInFrames], [0, dir * -26], { extrapolateRight: "clamp" });

  // Caption bar slides up + fades in over the first ~0.5s.
  const capSp = spring({ frame: frame - 4, fps, config: { damping: 200 } });
  const hasVideo = !!beat.video_url && !!beat.is_video;
  const hasImage = !!beat.image_url;
  const fit = beat.image_fit === "contain" ? "contain" : "cover";
  const caption = beat.caption || (index === 0 ? headline : "");

  return (
    <AbsoluteFill style={{ background: BRAND.ink, overflow: "hidden" }}>
      {hasVideo ? (
        // Real-motion b-roll: full-bleed muted clip (clip audio would fight the voiceover).
        <OffthreadVideo
          src={staticFile(beat.video_url as string)}
          muted
          style={{
            position: "absolute",
            width: "100%",
            height: "100%",
            objectFit: "cover",
            // Stock b-roll often runs dark/moody; lift it so it reads on phones
            // and clears the QA dark-frame check.
            filter: "brightness(1.18) saturate(1.08) contrast(1.03)",
          }}
        />
      ) : hasImage ? (
        fit === "contain" ? (
          // Logo / icon: contained + centered on a branded card (cover would stretch it).
          <AbsoluteFill
            style={{
              background: `radial-gradient(1100px 1100px at 50% 38%, #1B2430 0%, ${BRAND.ink} 72%)`,
              justifyContent: "center",
              alignItems: "center",
              padding: 150,
            }}
          >
            <Img
              src={staticFile(beat.image_url as string)}
              style={{
                maxWidth: "70%",
                maxHeight: "52%",
                objectFit: "contain",
                transform: `scale(${1.02 + (scale - 1.06) * 0.4})`,
              }}
            />
          </AbsoluteFill>
        ) : (
          <Img
            src={staticFile(beat.image_url as string)}
            style={{
              position: "absolute",
              width: "100%",
              height: "100%",
              objectFit: "cover",
              transform: `scale(${scale}) translate(${panX}px, ${panY}px)`,
            }}
          />
        )
      ) : (
        // Headline / text-only beat: branded gradient card, big kinetic headline.
        <AbsoluteFill
          style={{
            background: `radial-gradient(1200px 1200px at 50% 30%, #1B2430 0%, ${BRAND.ink} 70%)`,
            justifyContent: "center",
            alignItems: "center",
            padding: 90,
          }}
        >
          <div
            style={{
              fontFamily: FONT_DISPLAY,
              fontWeight: 400,
              fontSize: 96,
              lineHeight: 1.0,
              color: BRAND.paper,
              textAlign: "center",
              letterSpacing: 0,
              textTransform: "uppercase",
              WebkitTextStroke: "2px rgba(0,0,0,0.7)",
              paintOrder: "stroke fill",
              transform: `scale(${0.94 + capSp * 0.06})`,
              opacity: capSp,
            }}
          >
            {caption || headline}
          </div>
        </AbsoluteFill>
      )}

      {/* Bottom legibility gradient (over full-bleed video + photo/screenshot beats) */}
      {(hasVideo || (hasImage && fit === "cover")) && (
        <AbsoluteFill
          style={{
            background:
              "linear-gradient(to bottom, rgba(0,0,0,0) 52%, rgba(0,0,0,0.30) 74%, rgba(0,0,0,0.74) 100%)",
          }}
        />
      )}

      {/* Top kicker: brand + LIVE-news chip — inside the safe zone (top 7.8%) */}
      <div
        style={{
          position: "absolute",
          top: SAFE_TOP,
          left: BRAND_INSET,
          display: "flex",
          alignItems: "center",
          gap: 14,
          opacity: 0.96,
        }}
      >
        <div
          style={{
            padding: "8px 18px",
            borderRadius: 999,
            background: BRAND.gold,
            color: BRAND.ink,
            fontFamily: FONT,
            fontWeight: 800,
            fontSize: 26,
            letterSpacing: 1,
          }}
        >
          {kicker}
        </div>
      </div>

      {/* Top-right brand mark — Your Brand. Symmetric with the kicker (same SAFE_LEFT
          inset on both sides) so the top row is balanced. The action rail only
          reaches the lower 2/3, so the very top strip is safe at this inset. */}
      <div
        style={{
          position: "absolute",
          top: SAFE_TOP,
          right: BRAND_INSET,
          display: "flex",
          alignItems: "center",
          gap: 8,
          fontFamily: FONT,
          fontWeight: 800,
          fontSize: 28,
          letterSpacing: 0.5,
          opacity: 0.98,
          textShadow: "0 2px 8px rgba(0,0,0,0.55)",
        }}
      >
        <span style={{ color: "#FFFFFF" }}>Mas</span>
        <span style={{ color: BRAND.gold, marginLeft: -6 }}>-AI</span>
      </div>

      {/* Caption bar over the visual (the per-beat on-screen line) */}
      {(hasVideo || hasImage) && caption && (
        <div
          style={{
            position: "absolute",
            left: SAFE_LEFT,
            right: SAFE_RIGHT,
            bottom: SAFE_BOTTOM,
            opacity: capSp,
            transform: `translateY(${(1 - capSp) * 22}px)`,
          }}
        >
          <div
            style={{
              display: "inline-block",
              padding: "16px 26px",
              borderRadius: 16,
              background: "rgba(11,14,17,0.72)",
              backdropFilter: "blur(8px)",
              WebkitBackdropFilter: "blur(8px)",
              borderLeft: `6px solid ${BRAND.teal}`,
              color: BRAND.paper,
              fontFamily: FONT_DISPLAY,
              fontWeight: 400,
              fontSize: 56,
              lineHeight: 1.04,
              letterSpacing: 0.5,
              textTransform: "uppercase",
              textShadow: "0 2px 6px rgba(0,0,0,0.5)",
              maxWidth: 940,
            }}
          >
            {caption}
          </div>
        </div>
      )}
    </AbsoluteFill>
  );
};

// ─── Final "why it matters" recap card (clean white, premium LinkedIn look) ───
const RecapCard: React.FC<{ recap: { title: string; bullets: string[] } }> = ({ recap }) => {
  const frame = useCurrentFrame(); // local
  const { fps } = useVideoConfig();
  const cardSp = spring({ frame, fps, config: { damping: 200 } });
  const bullets = (recap.bullets || []).slice(0, 3);

  return (
    <AbsoluteFill style={{ background: BRAND.paper, justifyContent: "center", padding: 90 }}>
      {/* faint dot grid for texture */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          backgroundImage: "radial-gradient(circle, #E2E8F0 1.5px, transparent 1.6px)",
          backgroundSize: "30px 30px",
          opacity: 0.5,
        }}
      />
      <div style={{ opacity: cardSp, transform: `translateY(${(1 - cardSp) * 18}px)` }}>
        <div
          style={{
            fontFamily: FONT,
            fontWeight: 800,
            fontSize: 34,
            letterSpacing: 3,
            color: BRAND.teal,
            marginBottom: 18,
          }}
        >
          WHY IT MATTERS
        </div>
        <div
          style={{
            fontFamily: FONT_DISPLAY,
            fontWeight: 400,
            fontSize: 92,
            lineHeight: 1.0,
            color: BRAND.slate,
            letterSpacing: 0,
            marginBottom: 54,
          }}
        >
          {recap.title}
        </div>
        {bullets.map((b, i) => {
          const bs = spring({ frame: frame - 10 - i * 8, fps, config: { damping: 200 } });
          return (
            <div
              key={i}
              style={{
                display: "flex",
                alignItems: "flex-start",
                gap: 22,
                marginBottom: 30,
                opacity: bs,
                transform: `translateX(${(1 - bs) * 26}px)`,
              }}
            >
              <div
                style={{
                  flexShrink: 0,
                  width: 46,
                  height: 46,
                  borderRadius: 23,
                  background: BRAND.gold,
                  color: BRAND.ink,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  fontFamily: FONT,
                  fontWeight: 900,
                  fontSize: 28,
                  marginTop: 4,
                }}
              >
                ✓
              </div>
              <div
                style={{
                  fontFamily: FONT,
                  fontWeight: 600,
                  fontSize: 46,
                  lineHeight: 1.2,
                  color: "#1E293B",
                }}
              >
                {b}
              </div>
            </div>
          );
        })}
      </div>
      {/* Follow CTA pill — reinforces the spoken follow call-to-action */}
      <div
        style={{
          position: "absolute",
          bottom: 300,
          left: 90,
          right: 90,
          display: "flex",
          justifyContent: "center",
          opacity: cardSp,
        }}
      >
        <div
          style={{
            padding: "18px 38px",
            borderRadius: 999,
            background: BRAND.gold,
            color: BRAND.ink,
            fontFamily: FONT,
            fontWeight: 800,
            fontSize: 40,
            letterSpacing: 0.5,
          }}
        >
          ▶ Follow for daily AI news
        </div>
      </div>
      <div
        style={{
          position: "absolute",
          bottom: 70,
          left: 90,
          fontFamily: FONT,
          fontWeight: 800,
          fontSize: 30,
          color: "#94A3B8",
        }}
      >
        Powered by Your Brand
      </div>
    </AbsoluteFill>
  );
};

// ─── Main composition ─────────────────────────────────────────────────────────
export const NewsRecapVideo: React.FC<NewsRecapProps> = (props) => {
  const { durationInFrames, fps } = useVideoConfig();
  const frame = useCurrentFrame(); // global, for subtitles

  const beats = props.beats && props.beats.length ? props.beats : [{ caption: props.headline }];

  // Reserve the tail for the recap card (~6s or 22%, whichever is smaller),
  // start beats when the audio starts (frame 15), split the rest evenly.
  const recapFrames = Math.min(180, Math.max(90, Math.round(durationInFrames * 0.22)));
  const beatsTotal = Math.max(fps, durationInFrames - recapFrames - SUBTITLE_AUDIO_OFFSET);
  const perBeat = Math.max(fps, Math.floor(beatsTotal / beats.length));
  const recapStart = SUBTITLE_AUDIO_OFFSET + perBeat * beats.length;

  return (
    <AbsoluteFill style={{ background: BRAND.ink }}>
      {beats.map((beat, i) => {
        const from = SUBTITLE_AUDIO_OFFSET + i * perBeat;
        // Last beat absorbs the remainder up to the recap card.
        const dur = i === beats.length - 1 ? Math.max(fps, recapStart - from) : perBeat;
        return (
          <Sequence key={i} from={from} durationInFrames={dur}>
            <BeatScene beat={beat} index={i} durationInFrames={dur} headline={props.headline} kicker={props.kicker || "AI NEWS"} />
          </Sequence>
        );
      })}

      {/* Recap card holds to the end */}
      <Sequence from={recapStart}>
        <RecapCard recap={props.recap || { title: props.headline, bullets: [] }} />
      </Sequence>

      {/* Subtitles ride on top of everything, synced to the voice (global frame) */}
      <Subtitles subs={props.subtitles} frame={frame} />

      {/* Audio — 15-frame pre-roll, staticFile under public/ (same contract as infographic) */}
      {props.audio_url && (
        <Sequence from={SUBTITLE_AUDIO_OFFSET}>
          <Audio src={staticFile(props.audio_url)} />
        </Sequence>
      )}
    </AbsoluteFill>
  );
};

export const NEWS_RECAP_DEFAULT_PROPS: NewsRecapProps = {
  headline: "Breaking AI News",
  beats: [{ caption: "Breaking AI News" }],
  recap: { title: "Why it matters", bullets: ["Faster", "Cheaper", "Open"] },
  brand_footer: "Powered by Your Brand",
  kicker: "AI NEWS",
};
