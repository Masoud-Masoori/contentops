"""Local Whisper transcription.

Runs openai-whisper on the CPU/GPU to turn a downloaded reel's audio into:
  - full_text: the transcript as one string
  - segments: word-or-phrase-level chunks with timestamps (for voice-scene sync analysis)

Model size is controlled by WHISPER_MODEL env var:
  tiny.en  (~40MB, ~10x realtime on CPU)  -- good default for short reels
  base.en  (~150MB, ~5x realtime)         -- better accuracy
  small.en (~500MB, ~2x realtime)
  medium.en (~1.5GB, ~realtime)

For 15-60 second reels, tiny.en is usually plenty and runs in seconds.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

_model = None


def _get_model():
    global _model
    if _model is not None:
        return _model
    import whisper
    name = os.getenv("WHISPER_MODEL", "tiny.en")
    # Default CPU on Windows single-GPU setups where Wan2GP/LTX hold the VRAM.
    device = os.getenv("WHISPER_DEVICE", "cpu")
    _model = whisper.load_model(name, device=device)
    return _model


def extract_audio(video_path: Path) -> Path:
    """Extract 16kHz mono WAV from a video file (Whisper's preferred input)."""
    wav_path = video_path.with_suffix(".wav")
    if wav_path.exists() and wav_path.stat().st_size > 0:
        return wav_path
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-ar", "16000", "-ac", "1", "-vn",
            "-loglevel", "error",
            str(wav_path),
        ],
        check=True,
        capture_output=True,
        timeout=120,
        # Windows: suppress the console window that would otherwise pop to foreground
        # and steal focus every time ffmpeg runs. No-op on Linux/Mac (flag is 0).
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return wav_path


def transcribe_video(video_path: Path) -> dict[str, Any]:
    """Transcribe a video file. Returns a dict saved as <video>.transcript.json.

    Cached: if the JSON already exists, returns it without re-running Whisper.
    """
    transcript_path = video_path.with_suffix(".transcript.json")
    if transcript_path.exists():
        return json.loads(transcript_path.read_text(encoding="utf-8"))

    wav = extract_audio(video_path)
    model = _get_model()
    result = model.transcribe(str(wav), verbose=False, fp16=False)

    out = {
        "text": result.get("text", "").strip(),
        "language": result.get("language", ""),
        "segments": [
            {
                "start": s.get("start"),
                "end": s.get("end"),
                "text": s.get("text", "").strip(),
            }
            for s in result.get("segments", [])
        ],
    }
    transcript_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    return out
