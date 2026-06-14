"""F5-TTS voice clone microservice on :9101 — replaces services/sisterproject_tts (Chatterbox).

F5-TTS is the 2026 SOTA open-source voice cloner: faster than Chatterbox/XTTS on
CPU, better prosody, smaller model (~1.5 GB), and runs cleanly in an isolated venv.

This service wraps F5-TTS's synthesis API behind the SAME HTTP contract as the
old sisterproject_tts service so contentops/video_render.py needs minimal changes:

  POST /synthesize
    Body: {"text": "...", "reference_wav": "<abs path>", "ref_text": "<optional>"}
    Returns: audio/mpeg MP3 bytes

  GET /health
    Returns: { service, status, model_loaded, cuda_available, default_reference, ... }

Why F5-TTS over Chatterbox:
  - 3-5× realtime CPU; with CUDA available and 5+ GB VRAM, ~30× realtime
  - Single-shot voice clone from a 6-15 second reference (sisterproject_voice.wav qualifies)
  - Cleaner audio output (less glitch artifacts than Chatterbox 0.1.x)
  - MIT license (vs Chatterbox's CC-BY-NC for some weights)

Operator setup:
  cd .\\services\\f5_tts
  py -3.11 -m venv .venv
  .venv\\Scripts\\pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128
  .venv\\Scripts\\pip install f5-tts soundfile flask
  # First /synthesize call lazy-downloads model weights (~1.5 GB) to models\\hf
  .venv\\Scripts\\python server.py

Add to .env:
  SISTERPROJECT_VOICE_URL=http://localhost:9101/synthesize
  SISTERPROJECT_VOICE_TIMEOUT_S=120
"""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
import time
from pathlib import Path

# Caches off C: drive — 1.5 GB model weight goes to models\hf
os.environ.setdefault("HF_HOME", "D:/Ideas/MODELS_ROOT/hf")
os.environ.setdefault("TRANSFORMERS_CACHE", os.environ["HF_HOME"])
os.environ.setdefault("TORCH_HOME", "D:/Ideas/MODELS_ROOT/torch_cache")

# torchcodec's bundled FFmpeg DLLs fail to load on Windows without the system
# libavcodec/libavformat libs on PATH (we have ffmpeg.exe but not the shared
# libs). torchaudio 2.9+ delegates `load()` to `load_with_torchcodec()` which
# unconditionally tries the torchcodec import. We monkey-patch BOTH functions
# with a soundfile-based loader before F5-TTS imports torchaudio. soundfile
# bundles libsndfile so WAV/FLAC/MP3 reads work without any FFmpeg DLL.
import torch
import torchaudio
import soundfile as _sf

def _load_with_soundfile(uri, frame_offset=0, num_frames=-1, normalize=True,
                         channels_first=True, format=None, buffer_size=4096,
                         backend=None):
    """Drop-in replacement for torchaudio.load_with_torchcodec using soundfile.

    Returns (torch.float32 tensor, sample_rate). Shape:
      - channels_first=True  → (C, T)
      - channels_first=False → (T, C)
    """
    import numpy as np
    frames = -1 if num_frames in (-1, None) else num_frames
    # soundfile.read returns (samples, channels) by default; always_2d=True
    # ensures consistent shape even for mono.
    audio, sr = _sf.read(str(uri), start=frame_offset, frames=frames,
                          dtype="float32", always_2d=True)
    if channels_first:
        audio = audio.T  # (T, C) → (C, T)
    return torch.from_numpy(np.ascontiguousarray(audio)), int(sr)

# Apply patch to both entry points F5-TTS might use
torchaudio.load_with_torchcodec = _load_with_soundfile
torchaudio.load = _load_with_soundfile
print("[f5-tts] patched torchaudio.load -> soundfile-based loader", flush=True)

from flask import Flask, jsonify, request, send_file

DEFAULT_REFERENCE = os.environ.get("F5_VOICE_REF", "D:/Ideas/sisterproject_voice.wav")
# Optional canonical transcript of the reference audio. F5-TTS works WITHOUT this
# (it auto-transcribes via Whisper) but providing it speeds up first-call by ~5s
# AND improves clone fidelity for short references.
DEFAULT_REFERENCE_TEXT = os.environ.get("F5_VOICE_REF_TEXT",
    "Hello, this is a clear test recording for voice cloning purposes.")
PORT = int(os.environ.get("F5_TTS_PORT", "9101"))
USE_GPU = os.environ.get("F5_TTS_GPU", "1") == "1"
F5_MODEL = os.environ.get("F5_TTS_MODEL", "F5TTS_v1_Base")  # latest

app = Flask(__name__)
_TTS = None  # lazy-loaded singleton (the F5-TTS API object)


def _load_model():
    """Lazy-load F5-TTS on first request. Cached for process lifetime.

    Loading is heavy: tokenizer + duration model + flow-matching model.
    Subsequent calls are fast.
    """
    global _TTS
    if _TTS is not None:
        return _TTS
    import torch
    from f5_tts.api import F5TTS

    device = "cuda" if (USE_GPU and torch.cuda.is_available()) else "cpu"
    print(f"[f5-tts] loading {F5_MODEL} on {device}...", flush=True)
    t0 = time.time()
    _TTS = F5TTS(
        model=F5_MODEL,
        device=device,
        # vocoder defaults to vocos which is fast + high quality
    )
    print(f"[f5-tts] loaded in {time.time()-t0:.1f}s", flush=True)
    return _TTS


def _wav_array_to_mp3(wav_array, sample_rate: int, mp3_path: Path) -> None:
    """Save numpy float32 wav array → mp3 via ffmpeg.

    F5-TTS returns audio as numpy float32 arrays. We pipe via WAV→ffmpeg→MP3 so the
    output is small (~40 KB / second of speech at 192 kbps) and supported everywhere.
    """
    import numpy as np
    import soundfile as sf

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as wav_tmp:
        wav_path = Path(wav_tmp.name)
    try:
        # Ensure float32 in [-1, 1]
        if isinstance(wav_array, np.ndarray) and wav_array.dtype != np.float32:
            wav_array = wav_array.astype(np.float32)
        if wav_array.ndim > 1:
            # F5-TTS sometimes returns (1, N); flatten to mono
            wav_array = wav_array.squeeze()
        sf.write(str(wav_path), wav_array, sample_rate, subtype="PCM_16")
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(wav_path),
             "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path)],
            check=True, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    finally:
        try:
            wav_path.unlink()
        except OSError:
            pass


@app.get("/health")
def health():
    import torch
    return jsonify({
        "service": "f5_tts",
        "status": "ok",
        "model": F5_MODEL,
        "model_loaded": _TTS is not None,
        "cuda_available": torch.cuda.is_available(),
        "device": "cuda" if (USE_GPU and torch.cuda.is_available()) else "cpu",
        "default_reference": DEFAULT_REFERENCE,
        "default_reference_exists": Path(DEFAULT_REFERENCE).exists(),
    })


@app.post("/synthesize")
def synthesize():
    """Clone the reference voice for the given text. Returns MP3 audio bytes.

    Body keys:
      text          (required)  - text to synthesize
      reference_wav (optional)  - path to voice reference (default: $F5_VOICE_REF)
      ref_text      (optional)  - canonical transcript of reference audio
                                  (auto-Whisper if omitted, slower)
      speed         (optional)  - speech speed 0.5-1.5 (default 1.0)
      cross_fade    (optional)  - crossfade between chunks in seconds (default 0.15)
    """
    body = request.get_json(force=True)
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "text is required"}), 400

    reference_wav = body.get("reference_wav") or DEFAULT_REFERENCE
    if not Path(reference_wav).exists():
        return jsonify({"error": f"reference_wav not found: {reference_wav}"}), 400

    # 2026-05-13 R6 - if caller passes ref_text="" explicitly, treat that as
    # "auto-transcribe" (let F5 Whisper the reference audio). The previous
    # `body.get(...) or DEFAULT` collapsed empty string to DEFAULT, which made
    # bleed unavoidable. Now empty / missing key both fall back to DEFAULT,
    # but caller can pass the sentinel "__auto__" to force auto-transcribe.
    raw_ref_text = body.get("ref_text", None)
    if raw_ref_text == "__auto__":
        ref_text = ""
    elif raw_ref_text:
        ref_text = raw_ref_text
    else:
        ref_text = DEFAULT_REFERENCE_TEXT
    speed = float(body.get("speed", 1.0))
    cross_fade = float(body.get("cross_fade", 0.15))

    print(f"[f5-tts] synthesizing {len(text)} chars (speed={speed}, ref={Path(reference_wav).name})...",
          flush=True)
    t0 = time.time()
    tts = _load_model()

    try:
        # F5-TTS API: infer(ref_file, ref_text, gen_text) returns (wav, sample_rate, spectrogram)
        wav, sr, _spec = tts.infer(
            ref_file=str(reference_wav),
            ref_text=ref_text,
            gen_text=text,
            speed=speed,
            cross_fade_duration=cross_fade,
            # Suppress F5-TTS internal stdout chatter (progress bars etc.)
            show_info=lambda *a, **k: None,
            progress=None,
        )
    except Exception as ex:
        print(f"[f5-tts] inference failed: {type(ex).__name__}: {ex}", flush=True)
        return jsonify({"error": f"{type(ex).__name__}: {ex}"}), 500

    with tempfile.TemporaryDirectory() as td:
        mp3_path = Path(td) / "out.mp3"
        try:
            _wav_array_to_mp3(wav, sr, mp3_path)
            audio_bytes = mp3_path.read_bytes()
        except Exception as ex:
            print(f"[f5-tts] mp3 mux failed: {ex}", flush=True)
            return jsonify({"error": f"mp3 mux: {ex}"}), 500

    dt = time.time() - t0
    print(f"[f5-tts] done in {dt:.1f}s ({len(audio_bytes):,} bytes)", flush=True)
    return send_file(
        io.BytesIO(audio_bytes),
        mimetype="audio/mpeg",
        as_attachment=False,
        download_name="f5tts.mp3",
    )


if __name__ == "__main__":
    print(f"[f5-tts] starting on :{PORT}  (model={F5_MODEL}, gpu={USE_GPU})", flush=True)
    # Single-thread: model is not thread-safe (shared CUDA context).
    app.run(host="127.0.0.1", port=PORT, threaded=False)
