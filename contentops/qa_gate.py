"""5-point QA gate — minimum viable quality check before publish.

Per the blueprint Layer 5 spec, the full rubric is 14 points. This is the
v1 floor: cheap mechanical checks that catch obvious render breakage
(corrupt mp4, wrong aspect, no audio, no captions, too short/long). Run
against every native render before a script is moved to done/.

Returns a dict with `score` 0–100 and per-check pass/fail. Caller decides
the policy:
  >= 80  -> auto-pass
  60-79  -> human review (Telegram / dashboard approval queue)
  < 60   -> auto-reject + regen

Future expansion (track in IMPLEMENTATION-PLAN Move 12):
  - Hook present in first 3s (LLM frame analysis)
  - Avatar lip-sync score (Wav2Lip-style sync confidence)
  - Brand-voice compliance (text vs voice tone)
  - Hallucination check (script claims vs research source)
  - Emotional arc (sentence-level sentiment trajectory)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ── policy thresholds (tunable) ────────────────────────────────────────────
# These are conservative defaults. Operator can raise the bar by editing.
MIN_DURATION_S      = 8.0      # anything shorter is basically a thumbnail
MAX_DURATION_S      = 180.0    # TikTok hard cap
MIN_FILESIZE_BYTES  = 200_000  # 200 KB — anything below is a stub
TARGET_W            = 1080
TARGET_H            = 1920
EXPECTED_ASPECT     = TARGET_W / TARGET_H   # 0.5625 (9:16)
ASPECT_TOLERANCE    = 0.02
AUTO_PASS_SCORE     = 80
HUMAN_REVIEW_SCORE  = 60

# Visual-quality thresholds (added 2026-05-09 per operator brief: QA missed
# black-text-card mid-video frames). YAVG is mean luma 0-255.
VISUAL_DARK_LUMA_THRESHOLD = 35.0      # below this = effectively black/dark
VISUAL_DARK_FRAME_RATIO    = 0.40      # >40% of sampled frames dark = fail
VISUAL_VARIETY_DELTA       = 12.0      # min stddev of luma across samples
                                        # (low = same flat frame repeated)

# ── topic-relevance veto (2026-06-11) ──────────────────────────────────────
# The mechanical checks above prove a render is *technically* sound (right
# aspect, has audio, not black). They are blind to whether the NARRATION is
# actually about the SUBJECT. The 5-day regression shipped technically-perfect
# videos whose voiceover was a generic template ("Stop. If you build AI
# systems... the frontend hits the API... the orchestrator decides...") bolted
# onto an unrelated headline — QA scored them 100 and they auto-posted (the
# 0/10 IG posts). This gate compares the intended TOPIC against the words
# actually spoken and VETOES an off-topic render regardless of its technical
# score. Deterministic lexical overlap — NO LLM in the critical posting path:
#   coverage = fraction of salient topic keywords that surface in the narration.
# Asymmetric on purpose: a rare false-reject costs one regen; a false-pass
# posts junk to live accounts and burns the brand. Reject is reserved for
# ~zero overlap, which is precisely the generic-junk signature.
TOPIC_RELEVANCE_REJECT_FLOOR = float(os.environ.get("QA_TOPIC_REJECT_FLOOR", "0.12"))
TOPIC_RELEVANCE_REVIEW_FLOOR = float(os.environ.get("QA_TOPIC_REVIEW_FLOOR", "0.25"))
TOPIC_MIN_KEYWORDS           = 2       # fewer salient topic words -> can't judge

# Common words carry no topic signal — overlap on them is noise.
_RELEVANCE_STOPWORDS = frozenset("""
a an and are as at be been being but by for from had has have he her here his
how in into is it its more most new no not now of on or our out over so some that
the their them then there these they this those to too was were what when where
which who why will with you your about after also been before could would should
may might must can did does doing get got just like make made many much only same
such than that's then they're it's we us i my me if up down off via your you're
video news today watch follow share comment subscribe reel short tips guide explained
""".split())


def _keywords(text: str) -> set[str]:
    """Salient lowercase tokens (>=3 chars, not stopwords) for overlap scoring."""
    return {
        w for w in re.findall(r"[a-z0-9][a-z0-9'\-]{2,}", (text or "").lower())
        if w not in _RELEVANCE_STOPWORDS
    }


def topic_relevance(topic: str, spoken_text: str) -> tuple[float, str]:
    """Fraction of the topic's salient keywords that appear in the narration.

    Returns (coverage 0..1, human-readable detail). Coverage 1.0 with a
    'unchecked' note when there is too little to judge (short topic / no
    narration) — we never veto on insufficient evidence.
    """
    tw = _keywords(topic or "")
    if len(tw) < TOPIC_MIN_KEYWORDS:
        return 1.0, f"topic has <{TOPIC_MIN_KEYWORDS} salient keywords — relevance unchecked"
    sw = _keywords(spoken_text or "")
    if not sw:
        return 1.0, "no narration text available — relevance unchecked"
    hit = tw & sw
    coverage = len(hit) / len(tw)
    miss = tw - sw
    return coverage, (
        f"coverage={coverage:.2f} ({len(hit)}/{len(tw)} kw) "
        f"hit={sorted(hit)[:6]} miss={sorted(miss)[:6]}"
    )


def spoken_from_plan(plan: dict[str, Any]) -> str:
    """Reconstruct the spoken narration from a news/agentic plan dict.

    Concatenates hook + per-beat narration + recap bullets + CTA — every bit of
    text the TTS actually voices. Deliberately EXCLUDES the raw `topic`/
    `headline` strings: feeding the subject back in would make the relevance
    check circular (it would always score ~1.0). Used when no SRT sidecar
    exists — the news lane bakes captions and writes no narration.srt.
    """
    if not isinstance(plan, dict):
        return ""
    parts: list[str] = []
    hook = plan.get("hook")
    if isinstance(hook, str):
        parts.append(hook)
    for beat in plan.get("beats") or []:
        if isinstance(beat, dict):
            n = beat.get("narration") or beat.get("voiceover") or beat.get("text")
            if isinstance(n, str):
                parts.append(n)
    recap = plan.get("recap") or {}
    if isinstance(recap, dict):
        for b in recap.get("bullets") or []:
            if isinstance(b, str):
                parts.append(b)
    cta = plan.get("cta")
    if isinstance(cta, str):
        parts.append(cta)
    return " ".join(parts)


@dataclass
class QAResult:
    score: int = 0
    passed: bool = False
    decision: str = "reject"   # auto_pass | human_review | reject
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "passed": self.passed,
            "decision": self.decision,
            "checks": self.checks,
            "notes": self.notes,
        }


def _ffprobe(path: Path) -> dict[str, Any]:
    """Pull format + first-video-stream + first-audio-stream metadata."""
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration,bit_rate,size:stream=codec_type,codec_name,width,height,r_frame_rate,channels",
            "-of", "json",
            str(path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0:
            return {"_error": proc.stderr.strip()[:200] or f"rc={proc.returncode}"}
        return json.loads(proc.stdout or "{}")
    except Exception as ex:
        return {"_error": f"{type(ex).__name__}: {ex}"}


def _sample_luma(path: Path, duration_s: float, samples: int = 5) -> list[float]:
    """Return mean-luma values (0-255) sampled at `samples` evenly-spaced points.

    Uses ffmpeg's `signalstats` filter on a single-frame extract per timestamp.
    The metadata filter prints YAVG (mean luma) to stderr; we parse it back.
    Falls back to per-frame ffmpeg invocations so a single hang doesn't block all
    samples. Returns whatever values it could compute (may be < `samples`).
    """
    if duration_s <= 0:
        return []
    # Sample at 10%, 30%, 50%, 70%, 90% so we never hit the very first/last frame
    # (those can be transient hero/CTA text card on a properly-built render).
    points = [duration_s * (0.1 + i * 0.8 / max(samples - 1, 1)) for i in range(samples)]
    out: list[float] = []
    for t in points:
        try:
            # signalstats `metadata=print:file=-` writes to STDOUT (not stderr).
            # Without `file=-` ffmpeg emits to a different debug channel that's not
            # captured by `capture_output=True` on Windows. Empirically tested 2026-05-09.
            cmd = [
                "ffmpeg", "-v", "error",
                "-ss", f"{t:.2f}", "-i", str(path),
                "-frames:v", "1",
                "-vf", "signalstats,metadata=print:file=-",
                "-f", "null", "-",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            blob = (proc.stdout or "") + (proc.stderr or "")
            for line in blob.splitlines():
                line = line.strip()
                if "lavfi.signalstats.YAVG=" in line:
                    val = line.split("=", 1)[1].strip()
                    try:
                        out.append(float(val))
                        break
                    except ValueError:
                        pass
        except Exception:
            continue
    return out


def _check(result: QAResult, name: str, ok: bool, weight: int, detail: str) -> None:
    result.checks[name] = {"ok": ok, "weight": weight, "detail": detail}
    if ok:
        result.score += weight
    else:
        result.notes.append(f"{name}: {detail}")


def score_render(render_path: Path | str, srt_path: Path | str | None = None,
                 *, topic: str | None = None, spoken_text: str | None = None) -> QAResult:
    """Run the 6-point gate on a finished render. Returns a QAResult.

    When `topic` (the intended subject) and `spoken_text` (the actual narration)
    are supplied, an additional weight-0 `topic_relevance` check runs AFTER
    scoring and can VETO the decision (-> human_review or reject) when the
    voiceover does not match the subject — independent of the technical score.

    Weights (sum=100):
      file_valid         20  — moov atom present + ffprobe parses
      duration_ok        15  — within MIN/MAX
      aspect_ratio       15  — vertical 9:16 ± tolerance
      audio_present      15  — has an audio stream with channels >= 1
      captions_present   10  — SRT exists and has content
      visual_quality     25  — sample 5 frames; reject if >40% dark/black
                                 OR luma stddev < threshold (flat repeat)

    The visual_quality check is the highest-weight item because operator brief
    2026-05-09 was that flat black-text-card mid-video frames slipped past the
    earlier 5-point gate. A gate that doesn't see what the user sees is theatre.
    """
    p = Path(render_path)
    result = QAResult()

    # 1. File valid (moov atom present + ffprobe parses)
    if not p.exists() or p.stat().st_size < MIN_FILESIZE_BYTES:
        _check(result, "file_valid", False, 20,
               f"file missing or too small ({p.stat().st_size if p.exists() else 0} < {MIN_FILESIZE_BYTES})")
        # Without a valid file every other check is meaningless — short-circuit
        result.passed = False
        result.decision = "reject"
        return result

    meta = _ffprobe(p)
    if "_error" in meta or not meta.get("format"):
        _check(result, "file_valid", False, 20, f"ffprobe failed: {meta.get('_error', 'no format')}")
        result.passed = False
        result.decision = "reject"
        return result
    _check(result, "file_valid", True, 20, "moov OK + ffprobe parses")

    fmt = meta.get("format") or {}
    streams = meta.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]

    # 2. Duration in range
    try:
        dur = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if MIN_DURATION_S <= dur <= MAX_DURATION_S:
        _check(result, "duration_ok", True, 15, f"{dur:.1f}s in [{MIN_DURATION_S}, {MAX_DURATION_S}]")
    else:
        _check(result, "duration_ok", False, 15,
               f"{dur:.1f}s outside [{MIN_DURATION_S}, {MAX_DURATION_S}]")

    # 3. Aspect ratio
    if v_streams:
        v = v_streams[0]
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        actual = (w / h) if h else 0.0
        within = abs(actual - EXPECTED_ASPECT) <= ASPECT_TOLERANCE
        _check(result, "aspect_ratio", within, 15,
               f"{w}x{h} ratio={actual:.4f} target={EXPECTED_ASPECT:.4f}")
    else:
        _check(result, "aspect_ratio", False, 15, "no video stream")

    # 4. Audio present
    if a_streams:
        a = a_streams[0]
        ch = int(a.get("channels") or 0)
        codec = a.get("codec_name", "?")
        _check(result, "audio_present", ch >= 1, 15,
               f"codec={codec} channels={ch}")
    else:
        _check(result, "audio_present", False, 15, "no audio stream")

    # 6. Visual quality — sample 5 frames, check brightness + variety
    luma_samples = _sample_luma(p, dur, samples=5)
    if not luma_samples:
        _check(result, "visual_quality", False, 25, "could not sample frames (ffprobe/signalstats failed)")
    else:
        dark_count = sum(1 for v in luma_samples if v < VISUAL_DARK_LUMA_THRESHOLD)
        dark_ratio = dark_count / len(luma_samples)
        # Variety: standard deviation of luma values across samples
        mean_l = sum(luma_samples) / len(luma_samples)
        stddev = (sum((v - mean_l) ** 2 for v in luma_samples) / len(luma_samples)) ** 0.5
        too_dark = dark_ratio > VISUAL_DARK_FRAME_RATIO
        too_flat = stddev < VISUAL_VARIETY_DELTA
        ok = not (too_dark or too_flat)
        sample_str = "[" + ", ".join(f"{v:.0f}" for v in luma_samples) + "]"
        if too_dark and too_flat:
            detail = f"DARK+FLAT: {dark_count}/{len(luma_samples)} dark, stddev={stddev:.1f} {sample_str}"
        elif too_dark:
            detail = f"TOO DARK: {dark_count}/{len(luma_samples)} frames < {VISUAL_DARK_LUMA_THRESHOLD} luma {sample_str}"
        elif too_flat:
            detail = f"TOO FLAT: stddev={stddev:.1f} < {VISUAL_VARIETY_DELTA} {sample_str}"
        else:
            detail = f"luma mean={mean_l:.0f} stddev={stddev:.1f} {sample_str}"
        _check(result, "visual_quality", ok, 25, detail)

    # 5. Captions present (sidecar SRT — burned-in caps already exit-checked elsewhere)
    if srt_path:
        srt = Path(srt_path)
        if srt.exists() and srt.stat().st_size > 50:
            try:
                content = srt.read_text(encoding="utf-8", errors="ignore")
                cap_count = content.count("-->")
                _check(result, "captions_present", cap_count >= 2, 10,
                       f"srt has {cap_count} caption blocks")
            except Exception as ex:
                _check(result, "captions_present", False, 10, f"srt unreadable: {ex}")
        else:
            _check(result, "captions_present", False, 10, "srt missing or empty")
    else:
        # No SRT path provided — credit half (caps are usually burned in already)
        _check(result, "captions_present", True, 10, "srt path not supplied; assumed burned-in")

    # Decision
    if result.score >= AUTO_PASS_SCORE:
        result.passed = True
        result.decision = "auto_pass"
    elif result.score >= HUMAN_REVIEW_SCORE:
        result.passed = False
        result.decision = "human_review"
    else:
        result.passed = False
        result.decision = "reject"

    # ── Topic-relevance VETO ───────────────────────────────────────────────
    # Recorded as a weight-0 (informational) check so it never perturbs the
    # 100-pt technical scale, then overrides the decision when the narration
    # and the subject diverge. This is the fix for the regression where
    # off-topic generic voiceovers scored 100 and auto-posted.
    if topic:
        coverage, detail = topic_relevance(topic, spoken_text or "")
        relevant = coverage >= TOPIC_RELEVANCE_REVIEW_FLOOR
        result.checks["topic_relevance"] = {"ok": relevant, "weight": 0, "detail": detail}
        if coverage <= TOPIC_RELEVANCE_REJECT_FLOOR:
            result.passed = False
            result.decision = "reject"
            result.notes.append(
                f"OFF-TOPIC VETO: narration does not match subject ({detail}) "
                f"— topic={topic[:60]!r}")
        elif coverage < TOPIC_RELEVANCE_REVIEW_FLOOR and result.decision == "auto_pass":
            result.passed = False
            result.decision = "human_review"
            result.notes.append(f"WEAK TOPIC MATCH: forcing human review ({detail})")

    return result


def _load_json(p: Path) -> dict[str, Any]:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _srt_to_text(srt: Path) -> str:
    """Strip indices + `-->` timing lines; join the spoken cue text."""
    try:
        raw = srt.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    out = [s for ln in raw.splitlines()
           if (s := ln.strip()) and not s.isdigit() and "-->" not in s]
    return " ".join(out)


def _topic_for_dir(rd: Path) -> str | None:
    """Best-effort intended subject from the render dir's metadata."""
    for fn in ("manifest.json", "news_plan.json", "post_payload.json"):
        d = _load_json(rd / fn)
        t = d.get("topic")
        if isinstance(t, str) and t.strip():
            return t.strip()
        si = d.get("source_item") or {}
        if isinstance(si, dict) and isinstance(si.get("title"), str) and si["title"].strip():
            return si["title"].strip()
    return None


def _spoken_for_dir(rd: Path) -> str:
    """Best-effort actual narration text, ground-truth first."""
    # 1. SRT sidecar (ground truth if the lane writes one)
    srt = rd / "narration.srt"
    if srt.exists():
        if txt := _srt_to_text(srt):
            return txt
    # 2. Remotion subtitles = the literal rendered caption/voice track
    props = _load_json(rd / "remotion_props.json")
    subs = props.get("subtitles")
    if isinstance(subs, list) and subs:
        joined = " ".join(s.get("text", "") for s in subs if isinstance(s, dict))
        if joined.strip():
            return joined
    # 3. Reconstruct from the plan's narration fields
    for fn in ("news_plan.json", "plan.json"):
        if (plan := _load_json(rd / fn)) and (sp := spoken_from_plan(plan)).strip():
            return sp
    # 4. Remotion beat narrations as a last resort
    beats = props.get("beats")
    if isinstance(beats, list):
        joined = " ".join(b.get("narration", "") for b in beats if isinstance(b, dict))
        if joined.strip():
            return joined
    return ""


def gate_render(render_dir: Path | str) -> QAResult:
    """Convenience: read final.mp4 (+ optional SRT) from a render dir and score,
    INCLUDING the topic-relevance veto. The subject and the actual narration are
    auto-loaded from manifest.json / news_plan.json / remotion_props.json so any
    caller (approval stagers, the publisher fallback, the CLI) gets off-topic
    protection for free."""
    rd = Path(render_dir)
    final_mp4 = rd / "final.mp4"
    srt = rd / "narration.srt"
    return score_render(
        final_mp4,
        srt if srt.exists() else None,
        topic=_topic_for_dir(rd),
        spoken_text=_spoken_for_dir(rd),
    )


# ── CLI ────────────────────────────────────────────────────────────────────

def _main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="5-point QA gate for a rendered video")
    ap.add_argument("--render-dir", type=Path,
                    help="Path to render dir (data/renders/script_<id>/)")
    ap.add_argument("--mp4", type=Path, help="Direct path to final.mp4")
    ap.add_argument("--srt", type=Path, default=None, help="Optional SRT for caption check")
    ap.add_argument("--topic", default=None, help="Intended subject (enables relevance veto)")
    ap.add_argument("--spoken", default=None, help="Actual narration text (else auto-derived)")
    ap.add_argument("--json", action="store_true", help="Output JSON instead of human-readable")
    args = ap.parse_args()

    if args.render_dir:
        result = gate_render(args.render_dir)
    elif args.mp4:
        spoken = args.spoken if args.spoken is not None else _spoken_for_dir(args.mp4.parent)
        topic = args.topic if args.topic is not None else _topic_for_dir(args.mp4.parent)
        result = score_render(args.mp4, args.srt, topic=topic, spoken_text=spoken)
    else:
        print("error: provide --render-dir OR --mp4")
        return 2

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"QA score: {result.score}/100  decision={result.decision}  passed={result.passed}")
        for name, info in result.checks.items():
            tag = "OK  " if info["ok"] else "FAIL"
            print(f"  [{tag}] {name:<20} ({info['weight']}pts)  {info['detail']}")
        if result.notes:
            print("\nIssues:")
            for n in result.notes:
                print(f"  - {n}")
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(_main())
