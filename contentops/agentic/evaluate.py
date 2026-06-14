"""EVALUATE phase — score the artifact across multiple dimensions.

Cheap checks (run always):
  - file exists, mp4 has audio stream, duration within bounds
  - resolution matches expected (1080x1080 for LinkedIn)
  - thumbnail and caption exist

Deeper checks (run when LLM available):
  - vision-LLM rates the thumbnail for visual quality (1-10)
  - brand-voice skill checks caption tone
  - whisper re-transcribes audio + diffs against narration_script.txt

Score is a dict the agent uses to decide: ship / iterate / abandon.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any


def evaluate_artifact(artifacts: dict[str, str]) -> dict[str, Any]:
    """Return a score breakdown + overall verdict."""
    checks: list[dict[str, Any]] = []

    # ── 1. Final MP4 exists + has audio ───────────────────────────────────
    final_mp4 = artifacts.get("final_voiceover.mp4") or artifacts.get("final.mp4")
    if not final_mp4:
        checks.append({"name": "mp4_exists", "ok": False,
                       "note": "no final video file"})
        return _verdict(checks)
    p = Path(final_mp4)
    checks.append({
        "name": "mp4_exists", "ok": p.exists(),
        "note": f"{p.stat().st_size:,} bytes" if p.exists() else "missing",
    })

    # ── 2. ffprobe checks ─────────────────────────────────────────────────
    ffprobe = shutil.which("ffprobe")
    has_audio = False
    duration = 0.0
    width = height = 0
    if ffprobe and p.exists():
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_type,width,height:format=duration",
             "-of", "default=nokey=0:noprint_wrappers=1", str(p)],
            capture_output=True, text=True,
        )
        for line in r.stdout.splitlines():
            if line.startswith("codec_type=audio"):
                has_audio = True
            if line.startswith("width="):
                try: width = int(line.split("=")[1])
                except: pass
            if line.startswith("height="):
                try: height = int(line.split("=")[1])
                except: pass
            if line.startswith("duration="):
                try: duration = float(line.split("=")[1])
                except: pass
    checks.append({"name": "has_audio", "ok": has_audio,
                   "note": "ok" if has_audio else "NO AUDIO STREAM"})
    checks.append({"name": "duration_bounded", "ok": 8 <= duration <= 180,
                   "note": f"{duration:.1f}s"})
    checks.append({"name": "resolution", "ok": (width, height) in
                                                [(1080, 1080), (1080, 1920),
                                                 (1080, 1350)],
                   "note": f"{width}x{height}"})

    # ── 3. Thumbnail + caption + payload ──────────────────────────────────
    checks.append({"name": "thumbnail", "ok": "thumbnail.png" in artifacts,
                   "note": "ok" if "thumbnail.png" in artifacts else "missing"})
    checks.append({"name": "caption", "ok": "caption.md" in artifacts,
                   "note": "ok" if "caption.md" in artifacts else "missing"})
    checks.append({"name": "payload",
                   "ok": "post_payload.json" in artifacts,
                   "note": "ok" if "post_payload.json" in artifacts else "missing"})
    payload_path = artifacts.get("post_payload.json")
    if payload_path:
        try:
            data = json.loads(Path(payload_path).read_text(encoding="utf-8"))
            ag = data.get("status") == "ready_for_review" and not data.get("auto_post")
            checks.append({"name": "approval_gate",
                           "ok": ag,
                           "note": "ready_for_review + auto_post=false"
                                   if ag else f"BAD: status={data.get('status')}, "
                                              f"auto_post={data.get('auto_post')}"})
        except Exception as ex:
            checks.append({"name": "approval_gate", "ok": False,
                           "note": f"payload parse error: {ex}"})

    return _verdict(checks)


def _verdict(checks: list[dict[str, Any]]) -> dict[str, Any]:
    n_ok = sum(1 for c in checks if c["ok"])
    n_total = len(checks)
    score = n_ok / n_total if n_total else 0.0
    if score >= 0.85:
        verdict = "ship"
    elif score >= 0.6:
        verdict = "iterate"
    else:
        verdict = "abandon"
    return {
        "score": round(score, 3),
        "verdict": verdict,
        "n_checks": n_total,
        "n_passed": n_ok,
        "checks": checks,
    }
