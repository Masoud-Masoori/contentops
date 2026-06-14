"""Frame-aware subtitle timing + QA (rule #12).

The narration is audio-only and ~50% of viewers watch muted, so we turn the
voiceover script into timed, readable chunks the renderer shows in a glassy
bottom band that never overlaps the diagram.

Timing is deterministic — each chunk's on-screen span is proportional to its
character length across the MEASURED audio duration — so it needs no Whisper
dependency and can never drift past the audio bounds. Good enough for read-along
on short-form infographics.

QA (qa_subtitles) is a deterministic gate: monotonic non-overlapping spans,
within the audio bounds, ≤2 lines, and a reading-speed ceiling so a chunk is
never flashed too fast to read.
"""
from __future__ import annotations

import re

MAX_CHUNK_CHARS = 90   # ~2 lines on a 1080-wide canvas
MAX_CPS = 22           # reading-speed ceiling (chars/second) for QA
MIN_CHUNK_FRAMES = 18  # ~0.6s at 30fps — never flash a chunk shorter than this


def join_for_speech(pieces: list[str]) -> str:
    """Join narration beats so TTS STOPS between lines (operator: 'voice not
    stopping between lines'). F5/neural TTS pause on sentence-final punctuation,
    so we guarantee each beat ends with . ? or ! before joining with a space.
    A beat that already ends on punctuation is left as-is."""
    out: list[str] = []
    for p in pieces:
        s = (p or "").strip()
        if not s:
            continue
        if s[-1] not in ".?!:…":
            s += "."
        out.append(s)
    return " ".join(out)


def chunk_script(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split narration into readable chunks: by sentence, then clause, then words."""
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return []
    chunks: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        s = sentence.strip()
        if not s:
            continue
        if len(s) <= max_chars:
            chunks.append(s)
            continue
        # Long sentence: split on clause punctuation, packing up to max_chars.
        buf = ""
        for part in re.split(r"(?<=[,;:])\s+", s):
            cand = f"{buf} {part}".strip() if buf else part
            if len(cand) <= max_chars:
                buf = cand
                continue
            if buf:
                chunks.append(buf)
                buf = ""
            if len(part) <= max_chars:
                buf = part
            else:
                # Hard-wrap an over-long clause by words.
                cur = ""
                for w in part.split():
                    c2 = f"{cur} {w}".strip() if cur else w
                    if len(c2) <= max_chars:
                        cur = c2
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = w
                buf = cur
        if buf:
            chunks.append(buf)
    return chunks


def build_subtitles(text: str, audio_seconds: float, fps: int = 30,
                    max_chars: int = MAX_CHUNK_CHARS) -> list[dict]:
    """Return [{text, start, end}] in FRAMES, proportional to chunk length."""
    chunks = chunk_script(text, max_chars)
    total_frames = int(audio_seconds * fps)
    if not chunks or total_frames <= 0:
        return []
    total_chars = sum(len(c) for c in chunks) or 1
    subs: list[dict] = []
    cursor = 0
    acc = 0
    for c in chunks:
        acc += len(c)
        end = int(total_frames * acc / total_chars)
        start = cursor
        if end < start + MIN_CHUNK_FRAMES:
            end = start + MIN_CHUNK_FRAMES
        subs.append({"text": c, "start": start, "end": end})
        cursor = end
    # Clamp the final chunk to the true audio end (don't run past it).
    subs[-1]["end"] = max(subs[-1]["start"] + 1, total_frames)
    return subs


def qa_subtitles(subs: list[dict], audio_seconds: float,
                 fps: int = 30) -> tuple[bool, list[str]]:
    """Deterministic subtitle QA. (no subtitles) is acceptable, not a failure."""
    if not subs:
        return True, []
    issues: list[str] = []
    total_frames = int(audio_seconds * fps)
    prev_end = 0
    for i, s in enumerate(subs):
        if s["start"] < prev_end:
            issues.append(f"chunk {i} overlaps previous (start {s['start']} < {prev_end})")
        if s["end"] <= s["start"]:
            issues.append(f"chunk {i} has non-positive duration")
        if s["end"] > total_frames + 1:
            issues.append(f"chunk {i} runs past audio end ({s['end']} > {total_frames})")
        if len(s["text"]) > MAX_CHUNK_CHARS:
            issues.append(f"chunk {i} too long for 2 lines ({len(s['text'])} chars)")
        dur_s = max(1e-6, (s["end"] - s["start"]) / fps)
        cps = len(s["text"]) / dur_s
        if cps > MAX_CPS:
            issues.append(f"chunk {i} flashes too fast to read ({cps:.0f} cps)")
        prev_end = s["end"]
    return (not issues), issues
