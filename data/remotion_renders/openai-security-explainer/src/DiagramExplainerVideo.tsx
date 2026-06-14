/**
 * DiagramExplainerVideo — animated concept-explainer (9:16 vertical, 1080×1920).
 *
 * The fix for the "0/10 RAG video" problem. Instead of dropping random stock
 * b-roll on top of a concept the model doesn't actually visualise, this comp:
 *   1. takes a structured DiagramSpec (nodes + edges + per-beat narration),
 *   2. lays it out deterministically with @dagrejs/dagre,
 *   3. reveals nodes/edges in sync with the spoken beats, so the diagram
 *      builds itself as SisterProject explains it — like 3Blue1Brown, but auto-gen.
 *
 * Driven by scripts/make_diagram_video.py. Spec authored by Opus 4.6 via
 * contentops/diagram_engine.py (chat_json_reason tier="hero").
 */
import React, { useMemo } from "react";
import {
  AbsoluteFill,
  Audio,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { loadFont as loadAnton } from "@remotion/google-fonts/Anton";
import dagre from "@dagrejs/dagre";

const { fontFamily: ANTON } = loadAnton();

const GOLD = "#D4A843";
const TEAL = "#2DD4BF";
const INK = "#0F1419";
const PAPER = "#F8FAFC";
const SANS = "system-ui, -apple-system, 'Segoe UI', sans-serif";

// Role → fill color. Keeps shape choice (semantic) decoupled from color (semantic).
const ROLE_FILL: Record<string, string> = {
  input: TEAL,
  process: GOLD,
  data: "#1E293B",
  decision: "#F59E0B",
  output: "#FACC15",
};
const ROLE_TEXT: Record<string, string> = {
  input: INK,
  process: INK,
  data: PAPER,
  decision: INK,
  output: INK,
};

export interface DiagramNode {
  id: string;
  label: string;
  sublabel?: string;
  shape: "box" | "circle" | "cylinder" | "diamond" | "pill";
  role: "input" | "process" | "data" | "decision" | "output";
}
export interface DiagramEdge {
  from: string;
  to: string;
  label?: string;
  style?: "solid" | "dashed";
}
export interface NarrationBeat {
  text: string;
  highlight_nodes?: string[];
  highlight_edges?: Array<[string, string]>;
}
export interface DiagramSpec {
  title: string;
  kicker?: string;
  layout?: "TB" | "LR";
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  hook: string;
  narration_beats: NarrationBeat[];
  recap: { title: string; bullets: string[] };
  cta: string;
}

export interface DiagramExplainerProps {
  spec: DiagramSpec;
  audio_url?: string;
  // Per-beat start times (seconds). If omitted, beats split the duration evenly.
  beat_starts_s?: number[];
  // Optional total duration hint (frames). Falls through to defaultProps.
  _durationInFrames?: number;
}

// ── Dagre layout, scaled into the diagram canvas region ─────────────────────
// dagre returns positions in its own coordinate space, where each node's (x,y)
// is the CENTRE of the box. We measure the resulting graph bbox, then scale
// uniformly so the whole graph fits the provided (areaW, areaH) with padding,
// preserving aspect ratio. Result: a function position(nodeId) -> {cx, cy}.
const computeLayout = (
  spec: DiagramSpec,
  areaW: number,
  areaH: number,
  nodeW = 280,
  nodeH = 130,
) => {
  const g = new dagre.graphlib.Graph({ compound: false, multigraph: false });
  g.setGraph({
    rankdir: spec.layout || "TB",
    nodesep: 70,
    ranksep: 110,
    marginx: 20,
    marginy: 20,
  });
  g.setDefaultEdgeLabel(() => ({}));
  spec.nodes.forEach((n) => g.setNode(n.id, { width: nodeW, height: nodeH }));
  spec.edges.forEach((e) => g.setEdge(e.from, e.to));
  dagre.layout(g);

  const bbox = g.graph() as unknown as { width: number; height: number };
  const layoutW = bbox.width || 1;
  const layoutH = bbox.height || 1;
  const scale = Math.min(areaW / layoutW, areaH / layoutH);
  const drawnW = layoutW * scale;
  const drawnH = layoutH * scale;
  const offsetX = (areaW - drawnW) / 2;
  const offsetY = (areaH - drawnH) / 2;

  return {
    scale,
    nodeOf: (id: string) => {
      const n = g.node(id) as unknown as { x: number; y: number; width: number; height: number };
      return {
        cx: offsetX + n.x * scale,
        cy: offsetY + n.y * scale,
        w: n.width * scale,
        h: n.height * scale,
      };
    },
    edgePoints: (src: string, dst: string) => {
      const e = g.edge(src, dst) as unknown as { points: Array<{ x: number; y: number }> } | undefined;
      if (!e?.points?.length) {
        const a = g.node(src) as { x: number; y: number };
        const b = g.node(dst) as { x: number; y: number };
        return [
          { x: offsetX + a.x * scale, y: offsetY + a.y * scale },
          { x: offsetX + b.x * scale, y: offsetY + b.y * scale },
        ];
      }
      return e.points.map((p) => ({ x: offsetX + p.x * scale, y: offsetY + p.y * scale }));
    },
  };
};

// Smooth path through a list of points (catmull-rom-ish via quadratic curves).
// dagre gives us 3+ waypoints; a straight polyline reads as rigid, so we curve.
const smoothPath = (pts: Array<{ x: number; y: number }>): string => {
  if (pts.length < 2) return "";
  if (pts.length === 2) return `M${pts[0].x},${pts[0].y} L${pts[1].x},${pts[1].y}`;
  let d = `M${pts[0].x},${pts[0].y}`;
  for (let i = 1; i < pts.length - 1; i++) {
    const xc = (pts[i].x + pts[i + 1].x) / 2;
    const yc = (pts[i].y + pts[i + 1].y) / 2;
    d += ` Q${pts[i].x},${pts[i].y} ${xc},${yc}`;
  }
  d += ` L${pts[pts.length - 1].x},${pts[pts.length - 1].y}`;
  return d;
};

// ── Per-shape SVG element. Sized to the dagre node box (w × h). ─────────────
const NodeShape: React.FC<{
  shape: DiagramNode["shape"];
  fill: string;
  w: number;
  h: number;
  opacity: number;
}> = ({ shape, fill, w, h, opacity }) => {
  const stroke = "rgba(255,255,255,0.18)";
  const sw = 2;
  switch (shape) {
    case "circle":
      return (
        <ellipse cx={w / 2} cy={h / 2} rx={w / 2 - 4} ry={h / 2 - 4}
          fill={fill} stroke={stroke} strokeWidth={sw} opacity={opacity} />
      );
    case "cylinder":
      return (
        <g opacity={opacity}>
          <rect x={4} y={h * 0.12} width={w - 8} height={h * 0.76}
            fill={fill} stroke={stroke} strokeWidth={sw} />
          <ellipse cx={w / 2} cy={h * 0.12} rx={(w - 8) / 2} ry={h * 0.12}
            fill={fill} stroke={stroke} strokeWidth={sw} />
          <ellipse cx={w / 2} cy={h * 0.88} rx={(w - 8) / 2} ry={h * 0.12}
            fill={fill} stroke={stroke} strokeWidth={sw} />
        </g>
      );
    case "diamond":
      return (
        <polygon
          points={`${w / 2},4 ${w - 4},${h / 2} ${w / 2},${h - 4} 4,${h / 2}`}
          fill={fill} stroke={stroke} strokeWidth={sw} opacity={opacity}
        />
      );
    case "pill":
      return (
        <rect x={4} y={4} width={w - 8} height={h - 8} rx={h / 2} ry={h / 2}
          fill={fill} stroke={stroke} strokeWidth={sw} opacity={opacity} />
      );
    case "box":
    default:
      return (
        <rect x={4} y={4} width={w - 8} height={h - 8} rx={14} ry={14}
          fill={fill} stroke={stroke} strokeWidth={sw} opacity={opacity} />
      );
  }
};

// Decide which beat index is "active" at the current frame, given beat start
// times. The active beat is the LATEST beat whose start_s <= t. Highlight
// state is CUMULATIVE — once a node has been highlighted, it stays bright.
const useActiveBeat = (beatStartsFrames: number[]): number => {
  const frame = useCurrentFrame();
  let active = -1;
  for (let i = 0; i < beatStartsFrames.length; i++) {
    if (frame >= beatStartsFrames[i]) active = i;
  }
  return active;
};

// ── The composition ─────────────────────────────────────────────────────────
export const DiagramExplainerVideo: React.FC<DiagramExplainerProps> = ({
  spec,
  audio_url,
  beat_starts_s,
}) => {
  const { width, height, fps, durationInFrames } = useVideoConfig();
  const frame = useCurrentFrame();

  // Layout region — top 22% reserved (kicker+title now sit in the safe zone at
  // y≈150-290, below the IG/TikTok grid-crop edge), bottom 24% for subtitle band.
  const headerH = Math.round(height * 0.22);
  const subtitleH = Math.round(height * 0.24);
  const diagramPad = 50;
  const areaX = diagramPad;
  const areaY = headerH + 10;
  const areaW = width - diagramPad * 2;
  const areaH = height - headerH - subtitleH - 20;

  const layout = useMemo(
    () => computeLayout(spec, areaW, areaH),
    [spec, areaW, areaH],
  );

  // Beat timing — if start times not provided, split duration evenly across beats.
  // Hook (intro) gets the first ~2s before any beat fires.
  const beats = spec.narration_beats;
  const beatStartsFrames = useMemo(() => {
    if (beat_starts_s?.length === beats.length) {
      return beat_starts_s.map((s) => Math.round(s * fps));
    }
    const introFrames = Math.min(2 * fps, Math.round(durationInFrames * 0.10));
    const perBeat = (durationInFrames - introFrames) / Math.max(1, beats.length);
    return beats.map((_, i) => Math.round(introFrames + i * perBeat));
  }, [beat_starts_s, beats, fps, durationInFrames]);

  const activeBeat = useActiveBeat(beatStartsFrames);

  // Cumulative highlights — every node/edge that has been touched by an active
  // beat stays lit. Wraps useMemo around a reducer over beats[0..activeBeat].
  const { litNodes, litEdges } = useMemo(() => {
    const ln = new Set<string>();
    const le = new Set<string>();   // key = "src->dst"
    for (let i = 0; i <= activeBeat; i++) {
      const b = beats[i];
      if (!b) continue;
      (b.highlight_nodes || []).forEach((n) => ln.add(n));
      (b.highlight_edges || []).forEach((p) => le.add(`${p[0]}->${p[1]}`));
    }
    return { litNodes: ln, litEdges: le };
  }, [activeBeat, beats]);

  // Subtitle text = current beat's narration (or the hook before any beat fires).
  const subtitle = activeBeat < 0 ? spec.hook : beats[activeBeat]?.text || "";
  const subOpacity = spring({
    frame: frame - (activeBeat < 0 ? 0 : beatStartsFrames[activeBeat]),
    fps,
    config: { damping: 200, stiffness: 120 },
  });

  return (
    <AbsoluteFill style={{ background: INK, fontFamily: SANS }}>
      {/* AI-themed soft background */}
      <AbsoluteFill
        style={{
          background:
            `radial-gradient(1200px 1200px at 78% 28%, rgba(45,212,191,0.16) 0%, transparent 55%), ` +
            `radial-gradient(900px 900px at 18% 88%, rgba(212,168,67,0.14) 0%, transparent 55%), ` +
            `linear-gradient(135deg, #0E1530 0%, ${INK} 60%)`,
        }}
      />

      {audio_url && <Audio src={staticFile(audio_url)} />}

      {/* Kicker + Your Brand wordmark + title — pushed into the cross-platform SAFE
          ZONE (top ~7.8%) so IG/TikTok chrome + the 1:1 grid crop don't chop them.
          Badges are symmetric (same 60px inset both sides). */}
      <div style={{ position: "absolute", top: 150, left: 60, padding: "10px 24px",
        borderRadius: 999, background: GOLD, color: INK, fontFamily: ANTON,
        fontSize: 32, letterSpacing: 1 }}>
        {spec.kicker || "AI EXPLAINER"}
      </div>
      <div style={{ position: "absolute", top: 156, right: 60, fontFamily: ANTON,
        fontSize: 40, color: PAPER, letterSpacing: 1 }}>
        MAS<span style={{ color: GOLD }}>-AI</span>
      </div>
      <div style={{ position: "absolute", top: 224, left: 60, right: 60,
        fontFamily: ANTON, fontSize: 64, color: PAPER, letterSpacing: 0,
        lineHeight: 1.02, textTransform: "uppercase" }}>
        {spec.title}
      </div>

      {/* Diagram SVG — sized to areaW × areaH, positioned under the header. */}
      <svg
        width={areaW}
        height={areaH}
        style={{ position: "absolute", left: areaX, top: areaY, overflow: "visible" }}
      >
        {/* Edges first (under nodes). */}
        {spec.edges.map((e, i) => {
          const lit = litEdges.has(`${e.from}->${e.to}`);
          const pts = layout.edgePoints(e.from, e.to);
          const d = smoothPath(pts);
          const op = lit ? 0.95 : 0.18;
          const dash = e.style === "dashed" ? "10 8" : undefined;
          const end = pts[pts.length - 1];
          const prev = pts[pts.length - 2] || pts[0];
          const ang = Math.atan2(end.y - prev.y, end.x - prev.x);
          // Pull the arrow tip back by ~14px so it sits on the node border, not inside.
          const tipX = end.x - Math.cos(ang) * 12;
          const tipY = end.y - Math.sin(ang) * 12;
          return (
            <g key={`${e.from}->${e.to}-${i}`}>
              <path d={d} fill="none" stroke={GOLD} strokeWidth={lit ? 4 : 2.5}
                strokeDasharray={dash} opacity={op}
                strokeLinecap="round" strokeLinejoin="round" />
              <polygon
                points={`${tipX},${tipY} ${tipX - 16 * Math.cos(ang - 0.45)},${tipY - 16 * Math.sin(ang - 0.45)} ${tipX - 16 * Math.cos(ang + 0.45)},${tipY - 16 * Math.sin(ang + 0.45)}`}
                fill={GOLD} opacity={op}
              />
              {e.label ? (
                <text
                  x={(pts[Math.floor(pts.length / 2)] || end).x}
                  y={(pts[Math.floor(pts.length / 2)] || end).y - 8}
                  fontFamily={SANS} fontSize={20} fontWeight={700}
                  fill={PAPER} opacity={op} textAnchor="middle"
                >
                  {e.label}
                </text>
              ) : null}
            </g>
          );
        })}

        {/* Nodes on top of edges. */}
        {spec.nodes.map((n) => {
          const pos = layout.nodeOf(n.id);
          const lit = litNodes.has(n.id);
          const fill = ROLE_FILL[n.role] || ROLE_FILL.process;
          const text = ROLE_TEXT[n.role] || INK;
          // Spring pulse when a node first lights up. Springs are stable across the
          // remainder of the video — opacity-only spring instead of scale to avoid
          // jitter as multiple nodes light in close succession.
          const beatIdx = beats.findIndex((b) => (b.highlight_nodes || []).includes(n.id));
          const springAt = beatIdx >= 0 ? beatStartsFrames[beatIdx] : 0;
          const reveal = lit
            ? spring({ frame: frame - springAt, fps, config: { damping: 180, stiffness: 90 } })
            : 0;
          const op = lit ? 0.35 + 0.65 * reveal : 0.35;
          return (
            <g key={n.id} transform={`translate(${pos.cx - pos.w / 2}, ${pos.cy - pos.h / 2})`}>
              <NodeShape shape={n.shape} fill={fill} w={pos.w} h={pos.h} opacity={op} />
              <text
                x={pos.w / 2} y={pos.h / 2 + (n.sublabel ? -8 : 6)}
                fontFamily={ANTON} fontSize={Math.min(32, pos.h * 0.30)}
                fill={text} textAnchor="middle" opacity={Math.max(0.6, op)}
                style={{ textTransform: "uppercase", letterSpacing: 0.5 }}
              >
                {n.label}
              </text>
              {n.sublabel ? (
                <text
                  x={pos.w / 2} y={pos.h / 2 + 22}
                  fontFamily={SANS} fontSize={Math.min(20, pos.h * 0.18)} fontWeight={600}
                  fill={text} textAnchor="middle" opacity={Math.max(0.55, op)}
                >
                  {n.sublabel}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>

      {/* Subtitle band — current beat narration (or the hook before the first beat). */}
      <div
        style={{
          position: "absolute", left: 0, right: 0,
          bottom: 0, height: subtitleH,
          background: "linear-gradient(180deg, rgba(15,20,25,0) 0%, rgba(15,20,25,0.92) 30%)",
          display: "flex", alignItems: "center", justifyContent: "center",
          padding: "0 50px",
        }}
      >
        <div
          style={{
            fontFamily: ANTON, color: PAPER, fontSize: 64, lineHeight: 1.05,
            textTransform: "uppercase", textAlign: "center", letterSpacing: 0.5,
            textShadow: "0 4px 24px rgba(0,0,0,0.7)",
            opacity: interpolate(subOpacity, [0, 1], [0.2, 1]),
          }}
        >
          {subtitle}
        </div>
      </div>
    </AbsoluteFill>
  );
};

export const DIAGRAM_EXPLAINER_DEFAULT_PROPS: DiagramExplainerProps = {
  spec: {
    title: "What is RAG?",
    kicker: "AI EXPLAINER",
    layout: "TB",
    nodes: [
      { id: "user", label: "USER QUERY", shape: "circle", role: "input" },
      { id: "embed", label: "EMBED", sublabel: "vectorise the query", shape: "box", role: "process" },
      { id: "vdb", label: "VECTOR DB", shape: "cylinder", role: "data" },
      { id: "retrieve", label: "TOP-K MATCH", shape: "box", role: "process" },
      { id: "augment", label: "AUGMENT PROMPT", shape: "box", role: "process" },
      { id: "llm", label: "LLM", shape: "pill", role: "process" },
      { id: "answer", label: "GROUNDED ANSWER", shape: "circle", role: "output" },
    ],
    edges: [
      { from: "user", to: "embed", style: "solid" },
      { from: "embed", to: "vdb", style: "solid" },
      { from: "vdb", to: "retrieve", style: "solid" },
      { from: "retrieve", to: "augment", style: "solid" },
      { from: "user", to: "augment", style: "dashed", label: "raw" },
      { from: "augment", to: "llm", style: "solid" },
      { from: "llm", to: "answer", style: "solid" },
    ],
    hook: "EVERYONE USES RAG. ALMOST NOBODY KNOWS WHY IT ACTUALLY WORKS.",
    narration_beats: [
      { text: "An LLM only knows what it was trained on.", highlight_nodes: ["llm"], highlight_edges: [] },
      { text: "RAG fixes that. Here's how.", highlight_nodes: [], highlight_edges: [] },
      { text: "Your question is turned into a vector.", highlight_nodes: ["user", "embed"], highlight_edges: [["user", "embed"]] },
      { text: "We match it against your documents.", highlight_nodes: ["vdb", "retrieve"], highlight_edges: [["embed", "vdb"], ["vdb", "retrieve"]] },
      { text: "Top matches get bolted onto the prompt.", highlight_nodes: ["augment"], highlight_edges: [["retrieve", "augment"], ["user", "augment"]] },
      { text: "The LLM answers using your real facts.", highlight_nodes: ["llm", "answer"], highlight_edges: [["augment", "llm"], ["llm", "answer"]] },
    ],
    recap: {
      title: "RAG in 3 steps",
      bullets: ["Embed the question", "Pull top matches", "LLM grounds the answer"],
    },
    cta: "Follow Your Brand for the AI that actually matters.",
  },
};
