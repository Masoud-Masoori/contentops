/**
 * CoverCard v3 — eye-catching cover/thumbnail.
 * SisterProject's clean cutout SMALL in the right corner + the TOPIC inside a real FLUFFY
 * THOUGHT-CLOUD (overlapping puffs) with trailing mini-clouds toward her (she's
 * "thinking" the topic) + AI-themed neural background + Your Brand brand. STILL render
 * via make_cover.py at 9:16 / 1:1 / 16:9. Owned-tools only (rembg cutout + Remotion).
 */
import React from "react";
import { AbsoluteFill, Img, staticFile, useVideoConfig } from "remotion";
import { loadFont as loadAnton } from "@remotion/google-fonts/Anton";

const { fontFamily: ANTON } = loadAnton();
const GOLD = "#D4A843";
const TEAL = "#2DD4BF";
const INK = "#070B10";
const SANS = "system-ui, -apple-system, 'Segoe UI', sans-serif";

// ── Per-niche theming (2026-06-13) ───────────────────────────────────────────
// One brand skeleton (slate base + Your Brand gold wordmark + SisterProject + fluffy thought-
// cloud), one swappable ACCENT per niche → the CATEGORY is recognizable at a
// glance. The accent drives: background glow, neural mesh, kicker pill, the
// cloud's tint + colored halo, and SisterProject's rim-light. The cloud INTERIOR stays
// light (tint only colors its edge/underside), so the dark title never loses
// contrast — color is added, legibility is not spent.
const rgba = (hex: string, a: number): string => {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
};
interface Theme { accent: string; tint: string; tintDeep: string; fg: string; label: string; }
const THEMES: Record<string, Theme> = {
  cybersecurity: { accent: "#FF4D6D", tint: "#FBE0E6", tintDeep: "#E4B4C0", fg: "#FFFFFF", label: "CYBER SECURITY" },
  markets:       { accent: "#22C55E", tint: "#DCFCE7", tintDeep: "#A6D8BC", fg: "#06250F", label: "MARKETS" },
  news:          { accent: TEAL,      tint: "#D7F6F0", tintDeep: "#A6D6CE", fg: INK,       label: "AI NEWS" },
  education:     { accent: "#A855F7", tint: "#ECE2FF", tintDeep: "#C1ABDF", fg: "#FFFFFF", label: "AI EXPLAINER" },
  default:       { accent: GOLD,      tint: "#F2ECDB", tintDeep: "#D6C9A6", fg: INK,       label: "AI" },
};
const GENERIC_KICKERS = new Set(["", "AI NEWS", "AI EXPLAINER", "EXPLAINER", "NEWS"]);
// Infer the niche from an explicit hint, else from kicker+topic keywords. Order
// matters: a security item that's ALSO news should read CYBER (red), so danger
// words win first. The generic lane kicker ("AI NEWS" vs "AI EXPLAINER") only
// breaks the final tie (news teal vs education violet) when no keyword fires.
const resolveNiche = (niche: string | null | undefined, kicker: string, topic: string): Theme => {
  if (niche && THEMES[niche]) return THEMES[niche];
  const s = `${kicker} ${topic}`.toLowerCase();
  if (/(inject|hack|password|malware|phish|breach|ransom|exploit|vulnerab|threat|cyber|secur|secret|encrypt|crypto|worm|backdoor|spoof|\bcve\b|zero-?day|steal|leak|patch)/.test(s)) return THEMES.cybersecurity;
  if (/(stock|\bmarket|trading|trader|bitcoin|ethereum|nasdaq|s&p|\betf\b|portfolio|\bipo\b|valuation)/.test(s)) return THEMES.markets;
  if (/(lawsuit|sued|sues|fired|firing|layoff|raises|raised|funding|acquir|merger|unveil|announce|partnership|quarter|resign|\bban\b|regulat|launch)/.test(s)) return THEMES.news;
  if (/\bnews\b|bulletin/.test(s)) return THEMES.news;
  return THEMES.education;
};

/**
 * Word-aware font-size fitter: shrinks `base` until `text` fits inside
 * (w * 0.74) × (h * 0.66) — the usable interior of the fluffy cloud.
 *
 * Why a heuristic, not DOM measurement: Remotion stills render headless via
 * Chrome — we'd need to draw, measure, resize, redraw. A char-width estimate
 * (Anton ≈ 0.50em uppercase) is good enough and runs in microseconds.
 *
 * Algorithm: word-wrap simulate at current size → check line count fits the
 * vertical budget → shrink 8% and retry. Floors at 28px so even a paragraph-
 * length topic stays legible.
 */
const fitFontSize = (text: string, w: number, h: number, base: number): number => {
  const usableW = w * 0.74;
  const usableH = h * 0.66;
  let s = base;
  for (let i = 0; i < 16; i++) {
    const charsPerLine = Math.max(4, Math.floor(usableW / (s * 0.50)));
    const words = text.toUpperCase().split(/\s+/).filter(Boolean);
    const longest = words.reduce((m, w) => Math.max(m, w.length), 0);
    if (longest > charsPerLine) { s = Math.floor(s * 0.92); continue; }
    let lines = 1, used = 0;
    for (const word of words) {
      const add = word.length + (used ? 1 : 0);
      if (used + add > charsPerLine) { lines += 1; used = word.length; }
      else { used += add; }
    }
    if (lines * s * 1.02 <= usableH) return s;
    s = Math.floor(s * 0.92);
    if (s < 28) return 28;
  }
  return s;
};

export interface CoverProps {
  topic: string;
  kicker?: string;
  sisterproject_url?: string | null;
  niche?: string | null;   // explicit niche override; falls back to keyword inference
}

const NEURAL_NODES = [
  [120, 300], [340, 180], [560, 360], [250, 560], [480, 720], [700, 520],
  [160, 880], [420, 1020], [660, 880], [300, 1240], [560, 1180], [120, 1480],
];
const NEURAL_EDGES = [
  [0, 1], [1, 2], [0, 3], [3, 4], [2, 5], [4, 5], [3, 6], [6, 7], [7, 8],
  [4, 7], [5, 8], [7, 9], [9, 10], [10, 8], [6, 11], [9, 11],
];

const NeuralBg: React.FC<{ w: number; h: number; accent: string }> = ({ w, h, accent }) => (
  <svg width={w} height={h} style={{ position: "absolute", inset: 0, opacity: 0.5 }}>
    {NEURAL_EDGES.map(([a, b], i) => (
      <line key={i} x1={NEURAL_NODES[a][0]} y1={NEURAL_NODES[a][1]}
        x2={NEURAL_NODES[b][0]} y2={NEURAL_NODES[b][1]}
        stroke={accent} strokeWidth={1.5} opacity={0.16} />
    ))}
    {NEURAL_NODES.map(([x, y], i) => (
      <circle key={i} cx={x} cy={y} r={i % 3 === 0 ? 6 : 4}
        fill={i % 2 === 0 ? accent : GOLD} opacity={0.35} />
    ))}
  </svg>
);

// A realistic fluffy cumulus cloud (volumetric, not flat white) sized w×h, topic
// centered. 2026-06-02: upgraded for realism — radial gradient gives volume
// (bright top-left, cooler grey underside), many varied puffs make an organic
// edge, and a soft ambient-occlusion underside sells the "rounded" 3D look.
const CloudBubble: React.FC<{ topic: string; w: number; h: number; titleSize: number; tint: string; tintDeep: string; accent: string }> = ({
  topic, w, h, titleSize, tint, tintDeep, accent,
}) => {
  // Organic puff field — lots of varied ellipses make a fluffier, less "blobby"
  // rim than the old 11-puff version. Coords are fractions of w/h.
  const puffs: Array<[number, number, number, number]> = [
    // [cx%, cy%, rx%, ry%]
    [0.50, 0.64, 0.47, 0.32],  // main body
    [0.20, 0.44, 0.19, 0.25],  // upper-rim left→right
    [0.36, 0.30, 0.18, 0.25],
    [0.52, 0.26, 0.19, 0.27],
    [0.68, 0.30, 0.18, 0.26],
    [0.82, 0.44, 0.17, 0.24],
    [0.11, 0.60, 0.12, 0.19],  // side cheeks
    [0.89, 0.60, 0.12, 0.19],
    [0.28, 0.16, 0.10, 0.13],  // small top bumps (extra fluff, irregular)
    [0.44, 0.12, 0.10, 0.13],
    [0.59, 0.13, 0.10, 0.13],
    [0.74, 0.18, 0.09, 0.12],
    [0.16, 0.34, 0.08, 0.11],  // small filler puffs for organic edge
    [0.86, 0.34, 0.08, 0.11],
    [0.30, 0.86, 0.17, 0.10],  // bottom soft rim
    [0.62, 0.86, 0.18, 0.10],
    [0.48, 0.90, 0.14, 0.08],
  ];
  return (
    <div style={{ position: "relative", width: w, height: h }}>
      <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}
        style={{ position: "absolute", inset: 0, filter: `drop-shadow(0 26px 55px rgba(0,0,0,0.45)) drop-shadow(0 0 26px ${rgba(accent, 0.45)})` }}>
        <defs>
          {/* Volume: bright near top-left, soft cool-grey toward the bottom-right. */}
          <radialGradient id="cloudVol" cx="42%" cy="34%" r="78%">
            <stop offset="0%" stopColor="#FFFFFF" />
            <stop offset="62%" stopColor="#F4F7FA" />
            <stop offset="100%" stopColor={tint} />
          </radialGradient>
          {/* Soft top highlight for the sun-lit crown. */}
          <radialGradient id="cloudHi" cx="40%" cy="22%" r="42%">
            <stop offset="0%" stopColor="#FFFFFF" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#FFFFFF" stopOpacity="0" />
          </radialGradient>
        </defs>
        {/* Underside ambient-occlusion shadow (gives a rounded base, not a flat cut). */}
        <ellipse cx={w * 0.50} cy={h * 0.80} rx={w * 0.44} ry={h * 0.20}
          fill={tintDeep} opacity={0.6} />
        {/* The cloud body — all puffs filled with the volumetric gradient. */}
        <g fill="url(#cloudVol)">
          {puffs.map(([cx, cy, rx, ry], i) => (
            <ellipse key={i} cx={w * cx} cy={h * cy} rx={w * rx} ry={h * ry} />
          ))}
        </g>
        {/* Sun-lit crown highlight over the top puffs. */}
        <ellipse cx={w * 0.44} cy={h * 0.26} rx={w * 0.34} ry={h * 0.20}
          fill="url(#cloudHi)" />
      </svg>
      <div style={{
        position: "absolute", inset: 0, display: "flex", alignItems: "center",
        justifyContent: "center", padding: "0 14%", textAlign: "center",
      }}>
        <div style={{
          fontFamily: ANTON, textTransform: "uppercase", color: "#0F1419",
          fontSize: titleSize, lineHeight: 0.98, letterSpacing: 0,
        }}>
          {topic}
        </div>
      </div>
    </div>
  );
};

// Small trailing puff (a mini fluffy cloud, no text).
const MiniCloud: React.FC<{ x: number; y: number; s: number }> = ({ x, y, s }) => (
  <svg width={s * 1.8} height={s * 1.2} viewBox="0 0 90 60"
    style={{ position: "absolute", left: x, top: y, filter: "drop-shadow(0 6px 16px rgba(0,0,0,0.3))" }}>
    <g fill="rgba(255,255,255,0.95)">
      <ellipse cx={45} cy={40} rx={40} ry={18} />
      <ellipse cx={32} cy={28} rx={20} ry={18} />
      <ellipse cx={58} cy={26} rx={22} ry={20} />
    </g>
  </svg>
);

export const CoverCard: React.FC<CoverProps> = ({ topic, kicker = "AI NEWS", sisterproject_url, niche }) => {
  const { width, height } = useVideoConfig();
  const theme = resolveNiche(niche, kicker, topic);
  const pillLabel = GENERIC_KICKERS.has((kicker || "").toUpperCase().trim()) ? theme.label : kicker;
  const vertical = height > width;   // strict ">": a 1:1 square renders UNCROPPED, so it uses the wide top-anchored
                                     // layout — NOT the 9:16 grid-safe band (that band assumes ~1920h and, in a
                                     // 1080-tall square, drops the cloud onto SisterProject's face). 9:16 is unaffected.
  const isSquare = width === height;

  // ── Cloud dims (autofit aware) ──────────────────────────────────────────
  // Grow cloud ~10–18% for very long topics so we don't have to shrink the
  // font into illegibility. Font ALSO shrinks via fitFontSize as final guard.
  const baseW = vertical ? 840 : 760;
  const baseH = vertical ? 470 : 420;
  const baseSize = vertical ? 104 : 86;
  const grow = topic.length > 55 ? 1.18 : topic.length > 38 ? 1.10 : 1.0;
  const cw = Math.round(baseW * grow);
  const ch = Math.round(baseH * Math.min(grow, 1.12));
  const titleSize = fitFontSize(topic, cw, ch, baseSize);
  const cloudLeft = vertical ? 50 : 60;

  // ── 1:1 CENTER-SAFE ZONE (2026-06-02) ───────────────────────────────────
  // Instagram (and many feed crops) show a 9:16 post's grid tile as the CENTER
  // 1:1 square — only y∈[~0.22h, ~0.78h] survives; the top/bottom ~22% is cropped.
  // For the VERTICAL cover we therefore pull all key elements (kicker, wordmark,
  // cloud+title, brand) INTO that band so they read in BOTH the full Reel and the
  // grid tile. The neural-mesh background fills the top/bottom bleed.
  // Square/16:9 covers are never center-cropped → keep their original top anchors.
  const safeTopPx = Math.round(height * 0.245);   // ~470 on 1920 — just inside the crop's top edge
  const safeBotPx = Math.round(height * 0.245);   // mirror for the bottom row
  const cloudTop = vertical ? (safeTopPx + 96) : Math.round(0.15 * height);   // wide/square: clear the kicker pill so the cloud's top puffs+halo never clip it

  // ── Thought-trail anchors ───────────────────────────────────────────────
  // VERTICAL (2026-06-02): the trail starts at the TOP-LEFT of SisterProject's head and
  // rises to the cloud, bowing LEFT so the puffs sit in the open gap and NEVER
  // overlap her face (her face is to the right of headX). Just 2 small puffs.
  const headX = vertical ? 775 : (isSquare ? 830 : 1620);   // her head-top-LEFT edge
  const headY = vertical ? 1120 : (isSquare ? 700 : 380);   // her head-top area (square now bottom-anchored, not lifted)
  const cloudX = cloudLeft + cw * 0.80;
  const cloudY = cloudTop + ch * 0.90;
  const ctrlX = (headX + cloudX) / 2 - (isSquare ? 60 : vertical ? 70 : 120);  // bow LEFT
  const ctrlY = (headY + cloudY) / 2 - (vertical ? 20 : 50);
  const puffs = vertical
    ? [
        { t: 0.30, s: 16 },   // small, near her head-top-left
        { t: 0.72, s: 28 },   // larger, merging into the cloud
      ]
    : [
        { t: 0.22, s: 16 },
        { t: 0.55, s: 24 },
        { t: 0.85, s: 34 },
      ];
  const arcPoint = (t: number) => ({
    x: (1 - t) ** 2 * headX + 2 * (1 - t) * t * ctrlX + t ** 2 * cloudX,
    y: (1 - t) ** 2 * headY + 2 * (1 - t) * t * ctrlY + t ** 2 * cloudY,
  });

  return (
    <AbsoluteFill style={{ background: INK, overflow: "hidden" }}>
      {/* AI-themed background */}
      <AbsoluteFill
        style={{
          background:
            `radial-gradient(${vertical ? 1100 : 1400}px ${vertical ? 1100 : 1400}px at 78% 32%, ${rgba(theme.accent, 0.22)} 0%, transparent 55%), ` +
            `radial-gradient(900px 900px at 15% 12%, rgba(212,168,67,0.16) 0%, transparent 55%), ` +
            `linear-gradient(135deg, #0E1530 0%, ${INK} 60%)`,
        }}
      />
      <NeuralBg w={width} h={height} accent={theme.accent} />

      {/* SisterProject — clean head+torso cutout (rembg isnet, hand cropped). VERTICAL:
          lifted ~13% off the bottom so her FACE sits in the lower-center safe band
          (below the cloud, inside the IG 1:1 grid crop) instead of being a sliver.
          Square/wide keep the bottom anchor. */}
      {sisterproject_url && (
        <div style={{
          position: "absolute", right: vertical ? 28 : 24,
          bottom: vertical ? Math.round(height * 0.13) : 0,
          width: vertical ? "42%" : "27%", height: vertical ? "44%" : "74%", overflow: "hidden",
        }}>
          <Img src={staticFile(sisterproject_url)} style={{
            width: "100%", height: "100%", objectFit: "contain", objectPosition: "bottom center",
            filter: `drop-shadow(0 0 55px ${rgba(theme.accent, 0.38)})`,
          }} />
        </div>
      )}

      {/* Kicker chip + Your Brand wordmark — vertical: inside the 1:1 safe band
          (so they survive the IG grid crop); square/wide: original top anchor. */}
      <div style={{
        position: "absolute", top: vertical ? safeTopPx : 66, left: 70, padding: "12px 28px",
        borderRadius: 999, background: theme.accent, color: theme.fg, fontFamily: ANTON,
        fontSize: 36, letterSpacing: 1, boxShadow: `0 8px 26px ${rgba(theme.accent, 0.45)}`,
      }}>{pillLabel}</div>
      <div style={{
        position: "absolute", top: vertical ? safeTopPx + 6 : 72, right: 70,
        fontFamily: ANTON, fontSize: 44, color: "#FFFFFF", letterSpacing: 1,
      }}>MAS<span style={{ color: GOLD }}>-AI</span></div>

      {/* FLUFFY thought-cloud with the topic — dims + size already computed above
          (autofit + grow), so the trail anchor and cloud always agree. */}
      <div style={{ position: "absolute", left: cloudLeft, top: cloudTop }}>
        <CloudBubble topic={topic} w={cw} h={ch} titleSize={titleSize} tint={theme.tint} tintDeep={theme.tintDeep} accent={theme.accent} />
      </div>

      {/* Trailing mini thought-clouds — rendered AFTER the cloud (ON TOP) so they
          read as classic detaching thought-bubbles from SisterProject's head up to the big
          cloud. Anchored at her head-top-left + bowed left → never cover her face. */}
      {puffs.map((p, i) => {
        const pt = arcPoint(p.t);
        return <MiniCloud key={i} x={pt.x - p.s * 0.9} y={pt.y - p.s * 0.6} s={p.s} />;
      })}

      {/* Brand URL. VERTICAL (2026-06-02): CENTERED directly under the cloud —
          world-class "website credit" placement: a small gold dot + spaced
          uppercase wordmark, centered on the cloud's x-axis just below it, well
          clear of SisterProject (who's lower-right). Square/wide: original bottom-left. */}
      {vertical ? (
        <div style={{
          position: "absolute", left: cloudLeft, width: cw, top: cloudTop + ch + 18,
          display: "flex", alignItems: "center", justifyContent: "center", gap: 12,
        }}>
          <span style={{ width: 8, height: 8, borderRadius: 999, background: GOLD,
            display: "inline-block" }} />
          <span style={{ fontFamily: SANS, fontWeight: 800, fontSize: 32,
            color: "#CBD5E1", letterSpacing: 4, textTransform: "uppercase" }}>Your Brand.CO</span>
        </div>
      ) : (
        <div style={{
          position: "absolute", bottom: 50, left: 70,
          fontFamily: SANS, fontWeight: 800, fontSize: 30, color: "#94A3B8", letterSpacing: 1,
        }}>yourbrand</div>
      )}
    </AbsoluteFill>
  );
};

export const COVER_DEFAULT_PROPS: CoverProps = {
  topic: "AI just changed everything",
  kicker: "AI NEWS",
};
