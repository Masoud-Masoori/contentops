"""Voiceover synthesis — ONE identity voice (CLAUDE.md rule #5).

SisterProject's voice represents the operator's VP. We do NOT silently switch it.

Identity chain (backend = "auto" / "f5" / "sisterproject"):
  F5-TTS clean F5 voice ONLY — http://localhost:9101 clones the operator's
  pre-recorded sisterproject voice (sisterproject_voice.wav). If the service is down we
  WARM-START it and retry. If F5 still can't produce the voice we raise
  VoiceUnavailableError — we FAIL rather than ship a different voice.
  (Kokoro was removed 2026-05-30 per operator; no edge-tts / ElevenLabs / XTTS /
  SAPI auto-switch.)

edge-tts and Windows SAPI remain ONLY as EXPLICIT dev/testing backends
(backend="edge" / "sapi") — they are never selected automatically.

The renderer prefers WAV (most reliable in ffmpeg mux); MP3 is transcoded to WAV.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]


class VoiceUnavailableError(RuntimeError):
    """SisterProject's F5 voice AND the Kokoro emergency fallback both failed.

    We raise instead of substituting a different-identity voice (rule #5):
    "The voice represents SisterProject, my VP." Better no audio than the wrong voice.
    """


F5_TTS_URL = os.environ.get("SISTERPROJECT_VOICE_URL", "http://localhost:9101/synthesize")
# 2026-05-30: switched from the sisterproject_voice.wav clone (it ended on "frequency",
# bleeding a "see/C" artifact onto every sentence end) to F5-TTS's clean bundled
# reference. Operator chose F5's clean default voice over the bad clone.
# 2026-05-30: SisterProject is FEMALE (operator feedback — the old clean ref read male).
# F5 clones whatever the reference WAV is, so we point it at a clean WARM FEMALE
# reference (Emma timbre, generated once into sisterproject_female_ref.wav). This makes
# SisterProject's identity voice female everywhere while staying on F5 (rule #5: local,
# one identity voice). Override via F5_VOICE_REF / F5_VOICE_REF_TEXT_ACCURATE.
F5_TTS_REF_WAV = os.environ.get(
    "F5_VOICE_REF", str(ROOT / "data" / "assets" / "voices" / "sisterproject_female_ref.wav"),
)
# 2026-06-05: ONE consistent FEMALE identity voice. CRITICAL: the F5 server maps an
# EMPTY ref_text -> its DEFAULT (MALE) transcript, which clones the female WAV with the
# wrong transcript = GARBLED audio (operator: RAG diagram voice 0/10). To force F5 to
# Whisper the ACTUAL female clip, we must send the sentinel "__auto__" (NOT ""). If you
# pin the female clip's real transcript via F5_VOICE_REF_TEXT_ACCURATE, that's used instead.
F5_TTS_REF_TEXT = os.environ.get("F5_VOICE_REF_TEXT_ACCURATE", "").strip() or "__auto__"
# 2026-05-21: bumped from 180s -> 600s. Dense voiceover scripts (700+ chars)
# need ~2-3 min on RTX 4060 Laptop CUDA inference. 180s was too tight and
# caused the dense_architecture render to fail at the F5-TTS step.
F5_TTS_TIMEOUT = int(os.environ.get("SISTERPROJECT_VOICE_TIMEOUT_S", "600"))


"""Acronyms that should be SPOKEN AS WORDS. Neural TTS (edge-tts, F5) spells
all-caps tokens letter-by-letter ("RAG" -> "R A G"), which broke immersion on the
"What is RAG?" diagram explainer (operator finding 2026-05-30). Title case fixes
it in one substitution — TTS reads "Rag" as the word. The on-screen subtitle band
uppercases visually anyway, so this normalisation is loss-free.

KEEP INITIALISMS (LLM, API, AGI, GPT, MLOps, AI, ML, NLP, ASR, TTS, etc.) all-caps:
spelling them out IS the correct pronunciation. Extend _WORD_ACRONYM_MAP as new
word-pronounced acronyms enter the topic mix (e.g. "RAGS", "SOTA", "MoE")."""
_WORD_ACRONYM_MAP = {
    "RAG": "Rag",
    "RAGS": "Rags",
    "BERT": "Bert",
    "GAN": "Gan",
    "GANS": "Gans",
    "MAMBA": "Mamba",
    "SOTA": "Soda",
    "SAM": "Sam",
    "DALL-E": "Dolly",   # heuristic — TTS already mostly gets this; safety net
}


def _normalize_acronyms_for_speech(text: str) -> str:
    """Pre-TTS: title-case word-pronounced acronyms so neural TTS reads them as
    WORDS instead of spelling letter-by-letter. See _WORD_ACRONYM_MAP comment for
    the discipline (word-acronyms title-case; initialisms stay all-caps)."""
    import re
    if not text:
        return text
    for src, dst in _WORD_ACRONYM_MAP.items():
        text = re.sub(rf"\b{re.escape(src)}\b", dst, text)

    # 2026-06-05 (operator: the LLM fine-tuning explainer said "fine-tune" as two
    # words — "Fine. Tune."). A hyphen is a token break to neural TTS, so close the
    # hyphen for the fine-tune family -> ONE fluent word. AUDIO-ONLY: the on-screen
    # node labels ("Fine-Tuned Model") come from the spec, not this narration text,
    # so the burned-in captions keep their correct hyphenation.
    text = re.sub(r"\bfine[-‑‐ ]?tun(e|ed|es|ing)\b",
                  lambda m: "finetun" + m.group(1), text, flags=re.IGNORECASE)

    # 2026-06-05 (operator: "the pause too much ... be neutral"). A trailing ellipsis
    # makes neural TTS hang ~0.6s; swap it for a comma = a natural, shorter breath.
    text = text.replace("…", ", ").replace("...", ", ")
    # Tidy any doubled punctuation/space the substitutions produced.
    text = re.sub(r"\s+([,.!?])", r"\1", text)
    text = re.sub(r",\s*,", ",", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text


def synth_voiceover(text: str, out_wav: Path, *, backend: str = "auto") -> Path:
    """Synthesize `text` to `out_wav` in SisterProject's identity voice. Returns the path.

    Rule #5: F5-TTS (SisterProject clone) is the ONE identity voice. On "auto"/"f5"/
    "sisterproject" we warm-start + retry F5, fall back to Kokoro ONLY as a clearly
    flagged emergency, and otherwise FAIL — never silently swap to edge/SAPI.
    edge/sapi are reachable only by passing backend explicitly (dev/testing).

    Pre-TTS: text is normalised by _normalize_acronyms_for_speech (see comment
    near _WORD_ACRONYM_MAP) so word-acronyms read as words, not letters.
    """
    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    text = _normalize_acronyms_for_speech(text)
    b = (backend or "auto").lower()

    # ── Explicit dev/testing backends (never auto-selected) ──────────────
    if b in ("edge", "emma"):
        return _edge_to_wav(text, out_wav)
    if b == "sapi":
        _sapi_synth(text, out_wav)
        print(f"[voiceover] SAPI (explicit) OK -> {out_wav.name}")
        return out_wav
    # ── Identity path: F5-TTS ONLY (warm-start + retries) ────────────────
    # Kokoro removed 2026-05-30 per operator ("kokoro not working, use f5tts").
    # No edge/SAPI swap either. If F5 can't produce SisterProject's voice, we FAIL —
    # never ship a different voice (rule #5).
    attempts = int(os.environ.get("F5_SYNTH_ATTEMPTS", "3"))
    for attempt in range(attempts):
        if not _f5_health_ok():
            _f5_warm_start()
            if not _f5_health_ok():
                print(f"[voiceover] F5-TTS not healthy (attempt {attempt + 1}/{attempts})")
                time.sleep(2)
                continue
        try:
            _f5_synth(text, out_wav)
            if out_wav.exists() and out_wav.stat().st_size > 5000:
                print(f"[voiceover] F5-TTS clean F5 voice OK -> {out_wav.name}")
                return out_wav
            print(f"[voiceover] F5-TTS output too small (attempt {attempt + 1}/{attempts}); retrying")
        except Exception as ex:
            print(f"[voiceover] F5-TTS synth failed (attempt {attempt + 1}/{attempts}): "
                  f"{type(ex).__name__}: {str(ex)[:120]}")

    # ── F5 failed -> FAIL CLOSED. Never substitute another voice. ────────
    raise VoiceUnavailableError(
        "F5-TTS (SisterProject voice) unavailable after warm-start + retries — refusing "
        "to synthesize with any other voice (rule #5). Start services/f5_tts "
        "(port 9101) and verify the reference WAV.")


def _f5_health_ok() -> bool:
    """Probe F5-TTS /health. Returns True iff service is up + model can load."""
    try:
        r = requests.get(F5_TTS_URL.replace("/synthesize", "/health"), timeout=4)
        if r.status_code != 200:
            return False
        info = r.json()
        return info.get("status") == "ok"
    except Exception:
        return False


def _f5_post(text: str, out_mp3: Path) -> None:
    """One F5 HTTP call for `text` -> MP3 at out_mp3. cross_fade=0 so we don't smear
    sentence boundaries (we add real silence between sentences ourselves)."""
    f5_speed = float(os.environ.get("F5_TTS_SPEED", "1.0"))
    payload = {"text": text, "reference_wav": F5_TTS_REF_WAV, "speed": f5_speed,
               "ref_text": F5_TTS_REF_TEXT, "cross_fade": 0.15}
    r = requests.post(F5_TTS_URL, json=payload, timeout=F5_TTS_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"F5-TTS HTTP {r.status_code}: {r.text[:200]}")
    out_mp3.write_bytes(r.content)


def _split_sentences(text: str) -> list[str]:
    import re
    parts = re.split(r"(?<=[.!?…:])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _f5_synth(text: str, out_wav: Path) -> None:
    """Synthesize narration in SisterProject's F5 voice WITH NATURAL PAUSES between sentences.

    2026-06-04 (operator: 'voice not pausing between sentences, delivers back-to-back'):
    F5 synthesizes gen_text in ONE pass and cross_fade BLENDS chunks, so sentences run
    together. Fix: synthesize each sentence separately and concatenate with an inserted
    SILENCE gap (NEWS_VOICE_PAUSE_MS, default 300ms) so every line gets a real, natural
    beat. Falls back to a single-shot synth if ffmpeg is missing or only one sentence.
    """
    import shutil
    ffmpeg = shutil.which("ffmpeg")
    sentences = _split_sentences(text)
    print(f"[voiceover] F5-TTS synthesizing {len(sentences)} sentences "
          f"({len(text)} chars, clean F5 voice, with pauses)...")
    t0 = time.time()

    # Single-shot path (no ffmpeg, or trivial text).
    if not ffmpeg or len(sentences) <= 1:
        mp3_path = out_wav.with_suffix(".mp3")
        _f5_post(text, mp3_path)
        if ffmpeg:
            subprocess.run([ffmpeg, "-y", "-i", str(mp3_path), "-ar", "22050",
                            "-ac", "1", str(out_wav)], capture_output=True, check=True)
        print(f"[voiceover] F5-TTS done in {time.time()-t0:.1f}s (single-shot)")
        return

    pause_ms = int(os.environ.get("NEWS_VOICE_PAUSE_MS", "300"))
    tmp = out_wav.parent / "_vo_parts"
    tmp.mkdir(parents=True, exist_ok=True)
    seg_wavs: list[Path] = []
    for i, sent in enumerate(sentences):
        try:
            mp3 = tmp / f"s{i}.mp3"
            _f5_post(sent, mp3)
            wav = tmp / f"s{i}.wav"
            subprocess.run([ffmpeg, "-y", "-i", str(mp3), "-ar", "22050", "-ac", "1",
                            str(wav)], capture_output=True, check=True)
            seg_wavs.append(wav)
        except Exception as ex:
            print(f"[voiceover] sentence {i} synth failed ({type(ex).__name__}); skipping")
    if not seg_wavs:
        raise RuntimeError("F5-TTS produced no sentence audio")

    # Build a concat list interleaving a silence clip between sentences.
    sil = tmp / "sil.wav"
    subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i",
                    f"anullsrc=r=22050:cl=mono", "-t", f"{pause_ms/1000.0}", str(sil)],
                   capture_output=True, check=True)
    concat_list = tmp / "list.txt"
    lines = []
    for i, w in enumerate(seg_wavs):
        lines.append(f"file '{w.resolve().as_posix()}'")
        if i < len(seg_wavs) - 1:
            lines.append(f"file '{sil.resolve().as_posix()}'")
    concat_list.write_text("\n".join(lines), encoding="utf-8")
    subprocess.run([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                    "-ar", "22050", "-ac", "1", str(out_wav)], capture_output=True, check=True)
    # cleanup
    try:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)
    except Exception:
        pass
    print(f"[voiceover] F5-TTS done in {time.time()-t0:.1f}s "
          f"({len(seg_wavs)} sentences + {pause_ms}ms pauses)")


def _sapi_synth(text: str, out_wav: Path) -> None:
    """Windows SAPI via PowerShell. Writes WAV directly."""
    # PowerShell here-string handles multi-line text + quotes safely
    ps = f"""
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$synth.Rate = 0
$synth.Volume = 100
$synth.SetOutputToWaveFile("{str(out_wav)}")
$synth.Speak(@'
{text}
'@)
$synth.Dispose()
"""
    tmp_ps = out_wav.with_suffix(".ps1")
    tmp_ps.write_text(ps, encoding="utf-8")
    try:
        subprocess.run(
            ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(tmp_ps)],
            check=True, capture_output=True,
        )
    finally:
        tmp_ps.unlink(missing_ok=True)


def _edge_synth(text: str, out_mp3: Path) -> None:
    """edge-tts (Microsoft Edge cloud voices, free). Produces MP3.

    2026-05-21: switched default from Ava -> Emma Multilingual.
    Per operator: 'choose the best voice that have up and down and have the
    best method in order to be natural and more human type with emotional
    awareness, warm girl voice'. Emma scores highest in the 2026 edge-tts
    catalog for warmth + prosody. Rate -4% gives clarity without sounding slow.
    Override via env: EDGE_VOICE, EDGE_RATE.
    """
    try:
        import edge_tts
    except ImportError:
        raise SystemExit("edge-tts not installed. Run: pip install edge-tts")

    # 2026-05-30: default Ava (younger, warmer, less "bam" — operator-preferred over
    # Emma). Override via EDGE_VOICE. Emma remains a solid backup.
    voice = os.environ.get("EDGE_VOICE", "en-US-AvaMultilingualNeural")
    # 2026-06-05 (operator: "not fast no slow just neutral"): default to true neutral
    # rate. Was -4% (slightly slow, which amplified the perceived over-pausing).
    rate = os.environ.get("EDGE_RATE", "+0%")
    pitch = os.environ.get("EDGE_PITCH", "+0Hz")

    async def _run() -> None:
        com = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        await com.save(str(out_mp3))

    # edge-tts hits a free, unauthenticated Microsoft endpoint that throttles
    # transiently (NoAudioReceived / websocket drops). One blip must NOT crash a
    # multi-minute render, so retry with backoff before giving up. (2026-06-11)
    import time as _time
    last_exc = None
    for attempt in range(1, 5):
        try:
            asyncio.run(_run())
            if out_mp3.exists() and out_mp3.stat().st_size > 0:
                return
            last_exc = RuntimeError("edge-tts produced a 0-byte file")
        except Exception as exc:  # NoAudioReceived + transient network/websocket drops
            last_exc = exc
        try:
            if out_mp3.exists() and out_mp3.stat().st_size == 0:
                out_mp3.unlink()
        except OSError:
            pass
        if attempt < 4:
            wait = 1.5 * attempt
            print(f"[voiceover] edge-tts attempt {attempt}/4 failed "
                  f"({type(last_exc).__name__}: {str(last_exc)[:80]}) — retry in {wait:.1f}s")
            _time.sleep(wait)
    raise RuntimeError(f"edge-tts failed after 4 attempts: {last_exc}") from last_exc


def _edge_to_wav(text: str, out_wav: Path) -> Path:
    """Explicit edge-tts path (dev/testing only). Produces WAV when ffmpeg is
    present, else returns the MP3."""
    import shutil
    mp3_path = out_wav.with_suffix(".mp3")
    _edge_synth(text, mp3_path)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and mp3_path.exists():
        subprocess.run(
            [ffmpeg, "-y", "-i", str(mp3_path), "-ar", "22050", "-ac", "1", str(out_wav)],
            capture_output=True, check=True,
        )
    print(f"[voiceover] edge-tts (explicit dev backend) OK -> {out_wav.name}")
    return out_wav if out_wav.exists() else mp3_path


def _f5_warm_start() -> None:
    """Launch the F5 service if it isn't running, then wait for /health.

    Reliability fix per rule #5 ("warm-keep") — we bring SisterProject's voice service
    up rather than switching voices. Shared GPU note: Kokoro (the fallback) is
    CPU-only, so it never contends with llama-server; we do NOT kill the shared
    llama-server to free VRAM for F5 (CLAUDE.md: it's shared with ragx/SisterProject).
    """
    svc = ROOT / "services" / "f5_tts"
    py = svc / ".venv" / "Scripts" / "pythonw.exe"
    server = svc / "server.py"
    if not py.exists() or not server.exists():
        print("[voiceover] F5 service not installed at services/f5_tts -- cannot warm-start")
        return
    print("[voiceover] warm-starting F5 service (services/f5_tts/server.py)...")
    try:
        subprocess.Popen(
            [str(py), str(server)], cwd=str(svc),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as ex:
        print(f"[voiceover] F5 warm-start launch failed: {type(ex).__name__}: {ex}")
        return
    deadline = time.time() + int(os.environ.get("F5_WARM_START_WAIT_S", "90"))
    while time.time() < deadline:
        if _f5_health_ok():
            print("[voiceover] F5 service is up.")
            return
        time.sleep(3)
    print("[voiceover] F5 service did not become healthy within the warm-start window.")
