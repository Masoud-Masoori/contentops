"""make_diagram_video.py — animated CONCEPT EXPLAINER 9:16 orchestrator.

Fixes the 0/10 "RAG video" problem: instead of dropping stock b-roll on a concept
the LLM never actually visualised, we author a structured DiagramSpec (Opus
hero tier), narrate it beat-by-beat in SisterProject's voice, and render with dagre +
Remotion so the diagram BUILDS ITSELF as SisterProject explains it.

Pipeline:
  research_topic(topic)                  -> Perplexity grounded facts + citations
  diagram_engine.generate_diagram_spec   -> Opus 4.6 (tier="hero") JSON spec
  synth_voiceover(joined_narration)      -> F5 (default) or edge-tts Ava fallback
  per-beat start times (words-prop)      -> sync the highlights to the audio
  Remotion DiagramExplainerVideo render  -> dagre layout + spring reveals
  _export_previews                        -> thumbnail + gif

Usage:
  .venv/Scripts/python.exe scripts/make_diagram_video.py --topic "What is RAG?"
  .venv/Scripts/python.exe scripts/make_diagram_video.py --topic "Vector embeddings" --voice edge
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

REMOTION_DIR = ROOT / "data" / "remotion_renders" / "openai-security-explainer"
PUBLIC_DIR = REMOTION_DIR / "public" / "generated" / "diagram"
OUTPUT_ROOT = ROOT / "outputs" / "diagrams"

from contentops.research import research_topic
from contentops.diagram_engine import generate_diagram_spec, validate_diagram_spec
from contentops.animated_infographic import synth_voiceover
from contentops.remotion_util import (
    audio_seconds as _audio_seconds,
    ensure_remotion_deps as _ensure_remotion_deps,
    export_previews as _export_previews,
)


def slugify(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")[:80] or "diagram"


def _research_block(r: dict) -> str:
    """Flatten research_topic() output into a single text block the spec
    generator can consume. Keep it dense — Opus is paying for every token."""
    parts: list[str] = []
    if r.get("summary"):
        parts.append(r["summary"].strip())
    angles = r.get("angles") or []
    if angles:
        parts.append("ANGLES:\n" + "\n".join(f"- {a}" for a in angles))
    cites = r.get("citations") or []
    if cites:
        parts.append("SOURCES (verify against these — do NOT invent):\n"
                     + "\n".join(f"- {c}" for c in cites[:10]))
    return "\n\n".join(parts) or f"(no research available — rely on training knowledge)"


def _join_narration(spec: dict) -> str:
    """Concat hook + beats + CTA into a single voiceover text. The diagram
    composition uses per-beat start times to highlight nodes; the audio runs
    as one continuous WAV so we don't introduce sub-clip seams."""
    hook = (spec.get("hook") or "").strip()
    beats = [(b.get("text") or "").strip() for b in (spec.get("narration_beats") or [])]
    cta = (spec.get("cta") or "").strip()
    pieces = [hook] + beats + [cta]
    # Join so the voice STOPS between lines (each beat sentence-terminated).
    from contentops.subtitles import join_for_speech
    return join_for_speech(pieces)


def _per_beat_starts(spec: dict, total_s: float) -> list[float]:
    """Words-proportional per-beat start times (seconds).

    Why words-proportional vs even-split: even-split desyncs by ~1s when one
    beat is 4 words and another is 18. Whisper-aligned word timings would be
    perfect but add a heavy dep on this lane; the word-count proxy is good
    enough for the first pass (within ~300ms typically) and free.
    """
    beats = spec.get("narration_beats") or []
    if not beats:
        return []
    hook_words = max(1, len((spec.get("hook") or "").split()))
    cta_words = max(1, len((spec.get("cta") or "").split()))
    beat_words_each = [max(1, len((b.get("text") or "").split())) for b in beats]
    beat_words_total = sum(beat_words_each)
    total_words = hook_words + beat_words_total + cta_words

    hook_s = total_s * (hook_words / total_words)
    cta_s = total_s * (cta_words / total_words)
    body_s = max(0.5, total_s - hook_s - cta_s)

    starts: list[float] = []
    cursor = hook_s
    for w in beat_words_each:
        starts.append(round(cursor, 3))
        cursor += body_s * (w / beat_words_total)
    return starts


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(prog="make_diagram_video")
    ap.add_argument("--topic", required=True, help="Concept to explain, e.g. 'What is RAG?'")
    # 2026-05-30: default = "edge" (edge-tts Ava — younger, warmer, polished neural).
    # MATCHES the news pipeline default (scripts/make_news_video.py). Operator finding:
    # F5's clone of the female reference sounded "weird" / robotic-warm on the diagram
    # explainer. Emma/Ava direct from edge-tts is the polished baseline. Override with
    # --voice f5 to test the F5 SisterProject clone, --voice emma for the Emma backup, etc.
    ap.add_argument("--voice", default="edge", choices=["edge", "f5", "auto", "emma", "sapi"],
                    help="edge (default — Ava neural) | f5 (SisterProject clone) | emma | sapi")
    ap.add_argument("--out", default=None, help="Output dir (default outputs/diagrams/<slug>)")
    ap.add_argument("--spec-only", action="store_true",
                    help="Generate the spec JSON and stop (no voice, no render). Useful for tuning prompts.")
    ap.add_argument("--from-spec", default=None,
                    help="Path to an existing spec.json — skip research + Opus spec-gen and "
                         "re-voice/re-render from it. Use to fix narration on an already-good "
                         "video without regenerating (or paying for) its content.")
    args = ap.parse_args()

    slug = slugify(args.topic)
    # Resolve to absolute so the closing relative_to(ROOT) status print can't crash
    # an already-successful render when --out is passed as a relative path (which
    # would make make_diagram_video exit non-zero and motion_diagram_daily wrongly
    # report the render as failed).
    out_dir = (Path(args.out) if args.out else OUTPUT_ROOT / slug).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── 1+2. Spec: reuse an existing one (--from-spec) OR research + generate ──
    if args.from_spec:
        spec_path = Path(args.from_spec)
        print(f"[diagram] --from-spec: reusing {spec_path} (skipping research + Opus spec-gen)")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    else:
        # ── 1. Research ──────────────────────────────────────────────────
        print(f"[diagram] research: {args.topic}")
        r = research_topic(args.topic)
        if r.get("error"):
            print(f"[diagram] research warning: {r['error']}")
        block = _research_block(r)

        # ── 2. Spec generation (Opus tier="hero") ────────────────────────
        print(f"[diagram] generating spec (tier=hero / Opus 4.6 → Gemini Pro fallback)")
        spec = generate_diagram_spec(args.topic, block)
        if spec.get("abort"):
            print(f"[diagram] aborted: {spec['abort']}")
            return 3
        errs = validate_diagram_spec(spec)
        if errs:
            print(f"[diagram] spec has {len(errs)} validation issue(s) (continuing):")
            for e in errs[:8]:
                print(f"    - {e}")

    # 2026-06-03 — operator HARD rule: NO em-dash anywhere audience-facing. Strip them
    # from the WHOLE spec (title, hook, narration_beats, cta, node labels) BEFORE the
    # voiceover + on-screen subtitle render, so neither audio script nor burned-in
    # captions/titles can carry an em-dash. (Applies to reused --from-spec specs too.)
    from contentops.dashes import strip_emdash_deep
    spec = strip_emdash_deep(spec)
    (out_dir / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    print(f"[diagram] spec: {len(spec.get('nodes', []))} nodes / "
          f"{len(spec.get('edges', []))} edges / "
          f"{len(spec.get('narration_beats', []))} beats / layout={spec.get('layout', 'TB')}")

    if args.spec_only:
        print(f"[diagram] --spec-only requested; stopping after spec write -> {out_dir/'spec.json'}")
        return 0

    # ── 3. Voiceover (one WAV for the whole narration) ───────────────────
    voice_text = _join_narration(spec)
    wav_local = out_dir / "narration.wav"
    print(f"[diagram] voiceover backend={args.voice} ({len(voice_text)} chars)")
    try:
        synth_voiceover(voice_text, wav_local, backend=args.voice)
    except Exception as ex:
        print(f"[diagram] {args.voice} voiceover failed ({type(ex).__name__}: {ex}); "
              f"falling back to edge-tts")
        synth_voiceover(voice_text, wav_local, backend="edge")
    audio_s = _audio_seconds(wav_local)
    print(f"[diagram] narration {audio_s:.1f}s")

    # ── 4. Stage spec + audio into Remotion public/ ──────────────────────
    public_slug_dir = PUBLIC_DIR / slug
    public_slug_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(wav_local, public_slug_dir / "narration.wav")
    audio_rel = f"generated/diagram/{slug}/narration.wav"

    # ── 5. Per-beat start times (word-proportional) ──────────────────────
    starts = _per_beat_starts(spec, audio_s)

    # ── 6. Props file for the Remotion CLI ───────────────────────────────
    props = {
        "spec": spec,
        "audio_url": audio_rel,
        "beat_starts_s": starts,
        "_durationInFrames": int(audio_s * 30) + 30,   # +1s tail
    }
    props_path = out_dir / "props.json"
    props_path.write_text(json.dumps(props, ensure_ascii=False), encoding="utf-8")

    # ── 7. Render ────────────────────────────────────────────────────────
    _ensure_remotion_deps()
    out_mp4 = out_dir / "final.mp4"
    npx = shutil.which("npx") or "npx"
    cmd = [
        npx, "remotion", "render", "src/index.ts",
        "DiagramExplainerVideo", str(out_mp4.absolute()),
        "--props", str(props_path.absolute()),
        # concurrency=1 + extended timeout because llama-server contends for the
        # same GPU; Chrome's render workers OOM otherwise (same fix that landed
        # in make_news_video.py 2026-05-30).
        "--concurrency", "1", "--timeout", "240000",
    ]
    print(f"[diagram] rendering -> {out_mp4}")
    r = subprocess.run(cmd, cwd=str(REMOTION_DIR), encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out_mp4.exists():
        print(f"[diagram] render failed rc={r.returncode}")
        return 4

    # ── 7b. Prepend the COVER as a 2s opening frame (operator 2026-06-02):
    # cover at frame 0 → auto-thumbnail; voiceover pushed to t=2s so the video
    # loads during the cover hold. Best-effort — bare video ships if cover fails.
    try:
        from contentops.remotion_util import render_cover_still, prepend_cover
        cover_png = out_dir / "cover_9x16.png"
        kicker = (spec.get("kicker") or "AI EXPLAINER")
        if render_cover_still(spec.get("title") or args.topic, kicker, cover_png):
            if prepend_cover(out_mp4, cover_png, hold_s=2.0):  # 2s hold so the cover is actually SEEN (matches audio_s += 2.0 + log below)
                audio_s += 2.0
                print("[diagram] cover prepended (2s hold) — frame 0 is the cover, voice at 2s")
            else:
                print("[diagram] cover prepend failed — shipping without baked cover")
        else:
            print("[diagram] cover render failed — shipping without baked cover")
    except Exception as ex:
        print(f"[diagram] cover step skipped ({type(ex).__name__}: {ex})")

    # ── 8. Previews (from the cover-prepended video) ──────────────────────
    try:
        _export_previews(out_mp4, out_dir, audio_s)
    except Exception as ex:
        print(f"[diagram] preview export failed ({type(ex).__name__}: {ex})")

    print(f"[diagram] OK -> {out_mp4} ({out_mp4.stat().st_size:,} bytes)")
    try:
        rel = out_dir.relative_to(ROOT)
    except ValueError:
        rel = out_dir
    print(f"[diagram] spec ./{rel}/spec.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
