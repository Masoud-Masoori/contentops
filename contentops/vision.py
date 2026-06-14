"""Vision-layer analysis for harvested reels.

Extracts N evenly-spaced frames via ffmpeg, then runs the configured
VISION_STRATEGY against them to produce visual-pattern JSON.

Strategies (selected via contentops.config.harvest_rubric.VISION_STRATEGY):
  - "none"       : skip; return an empty dict (text-only harvest)
  - "local_vlm"  : call a local vision-language model running on
                   http://localhost:8091/v1 (expected: Qwen2-VL or similar
                   OpenAI-compat VLM server)
  - "claude_api" : call Claude Sonnet via Anthropic API
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .config.harvest_rubric import (
    FRAMES_PER_VIDEO,
    VISION_STRATEGY,
    VISUAL_RUBRIC,
)

load_dotenv()


def extract_frames(video_path: Path, n: int = FRAMES_PER_VIDEO) -> list[Path]:
    """Extract N evenly-spaced frames from a video as PNG files.

    Returns list of frame paths. Cached: if already extracted, skip re-running.
    """
    frames_dir = video_path.parent / "frames"
    frames_dir.mkdir(exist_ok=True)
    existing = sorted(frames_dir.glob("frame_*.png"))
    if len(existing) >= n:
        return existing[:n]

    # Get duration
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        dur = float(probe.stdout.strip())
    except ValueError:
        dur = 30.0

    # Evenly spaced timestamps, skip first/last 0.5s to avoid title cards
    step = (dur - 1.0) / n if dur > 2 else dur / n
    out_paths = []
    for i in range(n):
        t = 0.5 + step * i
        path = frames_dir / f"frame_{i:02d}.png"
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", f"{t:.2f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-q:v", "4",
                "-vf", "scale=-1:720",   # downscale to 720p max height
                str(path),
            ],
            capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if path.exists():
            out_paths.append(path)
    return out_paths


def _b64_image(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


# -------------------- STRATEGY: none --------------------

def _analyze_none(frames: list[Path]) -> dict[str, Any]:
    return {
        "strategy": "none",
        "frame_count": len(frames),
        "note": "Visual analysis skipped (VISION_STRATEGY='none'). "
        "Set VISION_STRATEGY to 'local_vlm' or 'claude_api' in "
        "contentops/config/harvest_rubric.py to enable.",
    }


# -------------------- STRATEGY: claude_api --------------------

def _analyze_claude(frames: list[Path]) -> dict[str, Any]:
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return {
            "strategy": "claude_api",
            "error": "ANTHROPIC_API_KEY not set in .env",
        }
    try:
        import anthropic
    except ImportError:
        return {
            "strategy": "claude_api",
            "error": "anthropic package not installed (pip install anthropic)",
        }

    client = anthropic.Anthropic(api_key=key)
    rubric_lines = "\n".join(f"- {k}: {v}" for k, v in VISUAL_RUBRIC.items())
    prompt = (
        "You analyze short-form video frames to extract reproducible visual style. "
        "The frames are evenly spaced samples from one short-form vertical video.\n\n"
        "Rate each rubric item once for the video AS A WHOLE (not per frame). "
        "Reply with a JSON object whose keys match the rubric keys exactly.\n\n"
        f"Rubric:\n{rubric_lines}"
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for p in frames:
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": _b64_image(p),
                },
            }
        )

    msg = client.messages.create(
        model=os.getenv("CLAUDE_VISION_MODEL", "claude-sonnet-4-5"),
        max_tokens=1500,
        messages=[{"role": "user", "content": content}],
    )
    raw = msg.content[0].text.strip() if msg.content else ""
    try:
        start, end = raw.find("{"), raw.rfind("}")
        parsed = json.loads(raw[start : end + 1]) if start >= 0 else {}
    except json.JSONDecodeError:
        parsed = {"parse_error": raw[:300]}
    parsed["strategy"] = "claude_api"
    parsed["frame_count"] = len(frames)
    return parsed


# -------------------- STRATEGY: local_vlm --------------------

def _analyze_local_vlm(frames: list[Path]) -> dict[str, Any]:
    """Expect a VLM server on http://localhost:8091/v1 (OpenAI-compat multimodal)."""
    import requests

    base = os.getenv("VLM_BASE_URL", "http://localhost:8091/v1")
    rubric_lines = "\n".join(f"- {k}: {v}" for k, v in VISUAL_RUBRIC.items())
    text_prompt = (
        "Analyze these evenly-spaced frames from one short vertical video and "
        "return a JSON object whose keys match the rubric exactly. One value "
        "for the whole video (not per frame).\n\n"
        f"Rubric:\n{rubric_lines}"
    )
    content = [{"type": "text", "text": text_prompt}]
    for p in frames:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{_b64_image(p)}"},
            }
        )
    try:
        r = requests.post(
            f"{base}/chat/completions",
            json={
                "model": os.getenv("VLM_MODEL", "qwen2-vl"),
                "messages": [{"role": "user", "content": content}],
                "max_tokens": 1500,
                "temperature": 0.2,
            },
            timeout=180,
        )
        r.raise_for_status()
        raw = (
            r.json()
            .get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        start, end = raw.find("{"), raw.rfind("}")
        parsed = json.loads(raw[start : end + 1]) if start >= 0 else {"parse_error": raw[:300]}
    except Exception as e:
        parsed = {"error": f"{type(e).__name__}: {e}"}
    parsed["strategy"] = "local_vlm"
    parsed["frame_count"] = len(frames)
    return parsed


# -------------------- STRATEGY: claude_cli (Max subscription) --------------------

def _analyze_claude_cli(frames: list[Path]) -> dict[str, Any]:
    """Use the Claude Code CLI (`claude -p`) — rides Max subscription, no per-token billing."""
    import subprocess

    if not frames:
        return {"strategy": "claude_cli", "error": "no frames"}

    rubric_lines = "\n".join(f"- {k}: {v}" for k, v in VISUAL_RUBRIC.items())
    frame_paths_block = "\n".join(f"- {p}" for p in frames)
    prompt = (
        "You are analyzing short-form video visual style. Below are "
        f"{len(frames)} evenly-spaced frames from ONE vertical reel. Read each "
        "image with the Read tool, then return a SINGLE JSON object (no prose "
        "before or after) whose keys match the rubric exactly. Describe the "
        "video AS A WHOLE, not per-frame.\n\n"
        f"Rubric:\n{rubric_lines}\n\n"
        f"Frame files (read these):\n{frame_paths_block}\n\n"
        "Output: raw JSON only."
    )

    try:
        r = subprocess.run(
            [
                "claude", "-p",
                "--permission-mode", "bypassPermissions",
                "--model", "sonnet",
                "--output-format", "text",
                "--add-dir", str(frames[0].parent),
                "--tools", "Read",
                prompt,
            ],
            capture_output=True, text=True, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"strategy": "claude_cli", "error": "timeout (180s)"}
    except FileNotFoundError:
        return {"strategy": "claude_cli", "error": "claude CLI not on PATH"}

    raw = (r.stdout or "").strip()
    if r.returncode != 0:
        return {
            "strategy": "claude_cli",
            "error": f"claude exit {r.returncode}: {(r.stderr or '')[:300]}",
        }
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {"strategy": "claude_cli", "parse_error": raw[:400]}
    try:
        parsed = json.loads(raw[start : end + 1])
    except json.JSONDecodeError as e:
        return {"strategy": "claude_cli", "parse_error": f"{e}: {raw[start:end+1][:300]}"}
    parsed["strategy"] = "claude_cli"
    parsed["frame_count"] = len(frames)
    return parsed


# -------------------- dispatch --------------------

_STRATEGIES = {
    "none": _analyze_none,
    "claude_cli": _analyze_claude_cli,
    "claude_api": _analyze_claude,
    "local_vlm": _analyze_local_vlm,
}


def analyze_video(video_path: Path) -> dict[str, Any]:
    frames = extract_frames(video_path)
    fn = _STRATEGIES.get(VISION_STRATEGY, _analyze_none)
    result = fn(frames)
    # save alongside the video so it's cached
    (video_path.parent / "vision.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return result
