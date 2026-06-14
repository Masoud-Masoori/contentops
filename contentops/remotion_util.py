"""Shared Remotion render helpers.

Extracted 2026-05-30 from the now-archived scripts/make_remotion_infographic.py so
the news/education pipeline (scripts/make_news_video.py) doesn't depend on a script
that has been retired. Pure ffmpeg/ffprobe/npm helpers — no infographic logic.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REMOTION_DIR = ROOT / "data" / "remotion_renders" / "openai-security-explainer"


def audio_seconds(path: Path) -> float:
    """Duration of an audio/video file via ffprobe (30.0 fallback)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 30.0
    r = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(r.stdout.strip())
    except Exception:
        return 30.0


def ensure_remotion_deps() -> None:
    """npm install in the Remotion project if node_modules is missing."""
    if not (REMOTION_DIR / "node_modules").exists():
        print(f"[setup] node_modules missing -- running npm install in {REMOTION_DIR}")
        subprocess.run(["npm", "install"], cwd=REMOTION_DIR, check=True)


def _probe_wh_fps(path: Path) -> tuple[int, int, int]:
    """Return (width, height, fps) of a video via ffprobe. Falls back to 1080x1920@30."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return (1080, 1920, 30)
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate",
             "-of", "csv=p=0:s=,", str(path)],
            capture_output=True, text=True,
        )
        w, h, rate = r.stdout.strip().split(",")
        num, den = (rate.split("/") + ["1"])[:2]
        fps = round(float(num) / float(den)) if float(den) else 30
        return (int(w), int(h), max(1, fps))
    except Exception:
        return (1080, 1920, 30)


def render_cover_still(topic: str, kicker: str, out_png: Path) -> Path | None:
    """Render the 9:16 Cover9x16 still for `topic` via make_cover.py (which stages
    SisterProject's cutout + props). Returns the cover PNG path, or None on failure.

    Reuses scripts/make_cover.py (the single cover source of truth) so the baked-in
    opening frame is identical to the standalone cover we also post as a thumbnail.
    """
    py = shutil.which("python") or str(ROOT / ".venv" / "Scripts" / "python.exe")
    cover_dir = out_png.parent / "_cover"
    cover_dir.mkdir(parents=True, exist_ok=True)
    cmd = [py, str(ROOT / "scripts" / "make_cover.py"),
           "--topic", topic, "--kicker", kicker, "--out", str(cover_dir)]
    try:
        subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=240)
    except Exception:
        return None
    made = cover_dir / "cover_9x16.png"
    if made.exists():
        shutil.copy2(made, out_png)
        return out_png
    return None


def prepend_cover(main_mp4: Path, cover_png: Path, *, hold_s: float = 2.0) -> bool:
    """Prepend `cover_png` as a `hold_s`-second silent opening clip to `main_mp4`
    (in place). After this: frame 0 = the cover (auto-thumbnail on every platform)
    AND the main video's audio/voiceover is pushed to t=hold_s (loads during the
    cover hold). Returns True on success; leaves main_mp4 untouched on failure.

    2026-06-13 (operator decision, supersedes the 2026-06-03 0.5s "flash"): hold_s
    defaults to 2.0s — a real, VISIBLE cover hold. The 0.5s flash was imperceptible
    ("there is no cover at sector 0"): ~15 frames is gone before a viewer registers
    the title/brand/category. 2s lets the cover read as an intentional title card
    (and reliably seeds the platform auto-thumbnail) while the main video + voice
    load behind it. Voice begins at t=hold_s.

    Uses the concat FILTER (not the demuxer) with explicit scale/fps/format
    normalization on both segments, so it's robust to SAR/timebase differences.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not main_mp4.exists() or not cover_png.exists():
        return False
    w, h, fps = _probe_wh_fps(main_mp4)
    tmp = main_mp4.with_suffix(".cover.mp4")
    fc = (
        f"[0:v]scale={w}:{h},setsar=1,fps={fps},format=yuv420p[cv];"
        f"[1:v]scale={w}:{h},setsar=1,fps={fps},format=yuv420p[mv];"
        f"[cv][2:a][mv][1:a]concat=n=2:v=1:a=1[v][a]"
    )
    cmd = [
        ffmpeg, "-y",
        "-loop", "1", "-t", f"{hold_s}", "-i", str(cover_png),     # 0: cover still
        "-i", str(main_mp4),                                        # 1: main (has audio)
        "-f", "lavfi", "-t", f"{hold_s}",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",   # 2: silence for cover
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart",
        str(tmp),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 10000:
        tmp.replace(main_mp4)
        return True
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    return False


def export_previews(raw_mp4: Path, out_dir: Path,
                    audio_secs: float) -> tuple[Path | None, Path | None]:
    """Extract a thumbnail PNG + a looping GIF preview from the MP4 (best-effort)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not raw_mp4.exists():
        return None, None
    thumb = out_dir / "thumbnail.png"
    gif = out_dir / "preview.gif"
    thumb_ts = max(0.5, audio_secs * 0.15)
    subprocess.run(
        [ffmpeg, "-y", "-ss", f"{thumb_ts}", "-i", str(raw_mp4),
         "-vframes", "1", "-q:v", "2", str(thumb)],
        capture_output=True,
    )
    gif_secs = min(6.0, max(2.0, audio_secs))
    palette = out_dir / "_palette.png"
    vf = "fps=12,scale=480:-1:flags=lanczos"
    subprocess.run(
        [ffmpeg, "-y", "-t", f"{gif_secs}", "-i", str(raw_mp4),
         "-vf", f"{vf},palettegen=stats_mode=diff", str(palette)],
        capture_output=True,
    )
    if palette.exists():
        subprocess.run(
            [ffmpeg, "-y", "-t", f"{gif_secs}", "-i", str(raw_mp4), "-i", str(palette),
             "-lavfi", f"{vf}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=3", str(gif)],
            capture_output=True,
        )
        try:
            palette.unlink()
        except OSError:
            pass
    return (thumb if thumb.exists() else None, gif if gif.exists() else None)
