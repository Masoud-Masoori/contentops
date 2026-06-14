# F5-TTS voice clone microservice (port 9101)

**Replaces** `services/sisterproject_tts/` (Chatterbox) as the canonical voice-clone path
for ContentOps. F5-TTS is the 2026 SOTA open-source voice cloner: faster than
Chatterbox/XTTS on CPU, better prosody, smaller model (~1.5 GB), MIT-licensed.

## Why this exists

The Chatterbox service worked but became unusable when 3 orphan llama-server
processes ate 15 GB of VRAM, forcing Chatterbox to spill to CPU. At CPU speed,
a 350-char narration took **~19 minutes** — incompatible with bulk renders.

F5-TTS solves both:
- ~3-5× realtime on CPU (vs Chatterbox's ~30× slowdown when GPU-starved)
- ~30× realtime on GPU (vs Chatterbox's ~5× even on a clean GPU)
- Better prosody and reference-voice fidelity

## Setup

### One-time install (operator)

```powershell
cd .\services\f5_tts
py -3.11 -m venv .venv

# Torch with CUDA 12.8 (matches main contentops .venv)
.venv\Scripts\pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128

# F5-TTS + audio + Flask
.venv\Scripts\pip install f5-tts soundfile flask

# First /synthesize call lazy-downloads model to models\hf
# (~1.5 GB, takes 1-2 min on broadband)
```

### Start service

```powershell
cd .\services\f5_tts
.venv\Scripts\python server.py
# Listens on http://127.0.0.1:9101
```

Or detach (recommended for long-running pipeline):

```powershell
Start-Process -FilePath '.\.venv\Scripts\python.exe' -ArgumentList 'server.py' `
  -WorkingDirectory '.' -WindowStyle Hidden `
  -RedirectStandardOutput '..\..\logs\f5_tts.out.log' `
  -RedirectStandardError '..\..\logs\f5_tts.err.log'
```

### Wire into ContentOps

Add to `.\.env`:

```
SISTERPROJECT_VOICE_URL=http://localhost:9101/synthesize
SISTERPROJECT_VOICE_TIMEOUT_S=120
F5_VOICE_REF=D:/Ideas/sisterproject_voice.wav
F5_VOICE_REF_TEXT="<canonical transcript of sisterproject_voice.wav>"
```

Test:
```powershell
curl http://127.0.0.1:9101/health
curl -X POST http://127.0.0.1:9101/synthesize -H "Content-Type: application/json" `
  -d '{\"text\":\"Hello from SisterProject\"}' --output test.mp3
```

## API contract

Same shape as the old `services/sisterproject_tts/` so `contentops/video_render.py`
needs no changes — just point `SISTERPROJECT_VOICE_URL` at port 9101.

```
POST /synthesize
  Content-Type: application/json
  Body: {
    "text":          "What if your whole company...",   (required)
    "reference_wav": "D:/Ideas/sisterproject_voice.wav",         (optional, default $F5_VOICE_REF)
    "ref_text":      "Hello, this is a clear...",        (optional, default $F5_VOICE_REF_TEXT)
    "speed":         1.0,                                 (optional, 0.5-1.5)
    "cross_fade":    0.15                                 (optional, seconds)
  }
  → 200 audio/mpeg (MP3 bytes)
  → 400 {"error": "..."}      (bad input)
  → 500 {"error": "..."}      (inference failure)

GET /health
  → 200 {
      service, status, model,
      model_loaded,    // true after first /synthesize
      cuda_available,
      device, default_reference, default_reference_exists
    }
```

## Voice reference

`F5_VOICE_REF` should be a clean 6–15 second WAV/MP3 of the voice you want to
clone. The default `D:/Ideas/sisterproject_voice.wav` is the existing brand reference.

`F5_VOICE_REF_TEXT` should be the EXACT transcript of that audio — F5-TTS uses
this to align phonemes to the reference. If empty, F5-TTS auto-transcribes via
Whisper which adds ~5s and slightly degrades clone quality.

## Troubleshooting

**`F5-TTS package not found`** — venv install incomplete. Re-run
`pip install f5-tts` in the venv.

**`ffmpeg: command not found`** — install ffmpeg, add to PATH. (Already required
by the rest of contentops.)

**First call takes 60-120 seconds** — that's model download (~1.5 GB) + first-load
weights to RAM. Subsequent calls are fast (10-30s for 350-char narration on
4060 GPU).

**`CUDA out of memory`** — kill any stale `llama-server.exe` processes. Or set
`F5_TTS_GPU=0` in env to force CPU mode (~3-5× realtime, still usable).

**Bad clone quality** — provide `F5_VOICE_REF_TEXT` matching your reference WAV
exactly. If reference is < 6 seconds, F5-TTS may struggle; record a longer one.
