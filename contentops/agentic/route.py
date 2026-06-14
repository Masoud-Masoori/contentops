"""ROUTE phase — given a planned action, pick the concrete tool chain.

Returns a `Route` dict:
  {
    "renderer":   {"id": "remotion_linkedin_arch", "command": "..."},
    "tts":        {"id": "f5_tts_sisterproject_clone", ...},
    "llm":        {"id": "claude_opus_46", ...},
    "fallbacks":  {"renderer": ["pillow_white_bg"], "tts": ["edge_tts_ava", "windows_sapi"]},
    "estimated_cost": "subscription_oauth + cuda_gpu_time",
    "estimated_time_s": 120,
  }
"""
from __future__ import annotations

import shutil
import subprocess
from typing import Any

from .catalog import REGISTRY, get_by_id, list_by_kind


def _f5_tts_alive() -> bool:
    try:
        import requests
        r = requests.get("http://127.0.0.1:9101/health", timeout=2)
        return r.status_code == 200
    except Exception:
        return False


def _claude_oauth_fresh() -> bool:
    """Quick check that Claude Code CLI OAuth is alive. Returns False on 401 or
    other auth failure. Caching this would be smart for production."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        # Try the Windows binary
        from pathlib import Path
        candidates = [
            Path.home() / ".local" / "bin" / "claude.exe",
            Path("C:/Users/masou/.local/bin/claude.exe"),
        ]
        claude_bin = next((str(c) for c in candidates if c.exists()), None)
    if not claude_bin:
        return False
    try:
        r = subprocess.run(
            [claude_bin, "-p", "ping", "--output-format", "text", "--max-turns", "1"],
            capture_output=True, text=True, timeout=10,
        )
        out = (r.stdout + r.stderr).lower()
        if "401" in out or "invalid" in out or "authent" in out.replace(" ", ""):
            return False
        return r.returncode == 0
    except Exception:
        return False


def _node_chrome_available() -> bool:
    """Check if Remotion's node + bundled chrome are usable."""
    npx = shutil.which("npx")
    if not npx:
        return False
    try:
        r = subprocess.run([npx, "--version"], capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def select_route(action: dict[str, Any]) -> dict[str, Any]:
    """Given a planned action, select the best concrete tool chain available
    RIGHT NOW (probes services to verify availability)."""
    # ── Renderer selection ──
    renderers_all = list_by_kind("renderer")
    renderer_primary = get_by_id(action.get("renderer_id", "remotion_linkedin_arch"))
    if renderer_primary and renderer_primary["id"] == "remotion_linkedin_arch":
        if not _node_chrome_available():
            print("[route] node/npx unavailable -> downgrading to Pillow")
            renderer_primary = get_by_id("pillow_white_bg")
    renderer_fallbacks = [
        r["id"] for r in renderers_all if r["id"] != (renderer_primary or {}).get("id")
    ]

    # ── TTS selection ──
    tts_pref = action.get("voice", "auto")
    if tts_pref in ("auto", "f5"):
        # Always SisterProject's F5 clone for the identity path (rule #5). The actual
        # synthesizer (voiceover.synth_voiceover) warm-starts F5 and, only on
        # hard failure, uses the Kokoro EMERGENCY fallback -- we never downgrade
        # to edge/SAPI here, and the telemetry stays honest (F5, not edge).
        tts_primary = get_by_id("f5_tts_sisterproject_clone")
        if not _f5_tts_alive():
            print("[route] F5-TTS not responding -> voiceover will warm-start it; "
                  "Kokoro is the emergency fallback (NOT edge).")
    elif tts_pref == "edge":
        tts_primary = get_by_id("edge_tts_ava")
    elif tts_pref == "sapi":
        tts_primary = get_by_id("windows_sapi")
    else:
        tts_primary = get_by_id("f5_tts_sisterproject_clone")
    tts_fallbacks = [
        t["id"] for t in list_by_kind("tts") if t["id"] != (tts_primary or {}).get("id")
    ]

    # ── LLM selection (for any in-pipeline LLM calls) ──
    llm_primary = get_by_id("claude_opus_46")
    if not _claude_oauth_fresh():
        print("[route] Claude OAuth expired -> downgrading LLM to Gemini")
        llm_primary = get_by_id("gemini_25_flash")
    llm_fallbacks = [
        l["id"] for l in list_by_kind("llm") if l["id"] != (llm_primary or {}).get("id")
    ]

    return {
        "renderer": renderer_primary,
        "tts": tts_primary,
        "llm": llm_primary,
        "fallbacks": {
            "renderer": renderer_fallbacks,
            "tts": tts_fallbacks,
            "llm": llm_fallbacks,
        },
        "estimated_cost": _cost_summary(renderer_primary, tts_primary, llm_primary),
        "estimated_time_s": _time_estimate(renderer_primary, tts_primary),
    }


def _cost_summary(r, t, l) -> str:
    classes = []
    for entry in (r, t, l):
        if entry:
            classes.append(f"{entry['kind']}={entry['cost_class']}")
    return " | ".join(classes)


def _time_estimate(r, t) -> int:
    """Very rough time estimate in seconds."""
    base = 30  # spec planning + Whisper + ffmpeg
    if t and t["id"] == "f5_tts_sisterproject_clone":
        base += 60   # F5-TTS synthesis
    elif t and t["id"] == "edge_tts_ava":
        base += 10
    if r and r["id"] == "remotion_linkedin_arch":
        base += 80   # Remotion bundle + render
    elif r and r["id"] == "pillow_white_bg":
        base += 200  # Pillow 1000+ frames
    return base
