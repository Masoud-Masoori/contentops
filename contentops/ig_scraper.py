"""Instagram scraper — harvests reels from tracked creators.

Two sources, in priority order:
  1. **URL list**: `data/ig_harvest/<handle>/urls.txt` — one reel URL per line.
     Downloaded via yt-dlp (works without login for public reels).
     THIS IS THE RECOMMENDED FLOW as of 2026 because IG has killed
     programmatic profile enumeration.
  2. **instaloader profile walk** (fallback): tries cached session -> fresh
     login -> anonymous. All three increasingly fail on modern IG; kept as
     a last resort for accounts where login still works.

Anti-rate-limit strategy (instaloader path):
  - Cap posts per handle per run (default 12)
  - Sleep 4-8s between post downloads
  - Cache session cookies to disk so subsequent runs skip login
  - Watermark the most recent shortcode we've seen per handle

This is a ONE-PASS scraper: we download metadata + mp4 once, then subsequent
processing (transcription, vision, pattern extraction) runs on the local
files — no re-fetch.
"""
from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path
from typing import Any, Iterator

import instaloader
from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parents[1]
HARVEST_DIR = ROOT / "data" / "ig_harvest"
SESSION_DIR = ROOT / "data" / "ig_session"
WATERMARK_PATH = ROOT / "data" / "ig_watermarks.json"


def _watermarks() -> dict[str, str]:
    if WATERMARK_PATH.exists():
        return json.loads(WATERMARK_PATH.read_text(encoding="utf-8"))
    return {}


def _save_watermarks(wm: dict[str, str]) -> None:
    WATERMARK_PATH.parent.mkdir(parents=True, exist_ok=True)
    WATERMARK_PATH.write_text(json.dumps(wm, indent=2), encoding="utf-8")


def _build_loader() -> instaloader.Instaloader:
    """Configured loader with session caching and throttling-friendly defaults."""
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    L = instaloader.Instaloader(
        dirname_pattern=str(HARVEST_DIR / "{profile}" / "{shortcode}"),
        filename_pattern="{shortcode}",
        download_pictures=False,         # thumbnails only when needed
        download_videos=True,            # we want the mp4
        download_video_thumbnails=True,
        download_geotags=False,
        download_comments=False,
        save_metadata=True,              # post JSON alongside video
        post_metadata_txt_pattern="",
        compress_json=False,
        quiet=True,
    )
    return L


def _login(L: instaloader.Instaloader) -> str:
    """Try cached session -> fresh login -> anonymous fallback.

    Returns a string describing the mode used, for logging.
    """
    user = os.getenv("INSTAGRAM_USERNAME", "").strip()
    pw = os.getenv("INSTAGRAM_PASSWORD", "").strip()
    if not user:
        return "anonymous (no INSTAGRAM_USERNAME)"

    session_file = SESSION_DIR / f"{user}.session"
    if session_file.exists():
        try:
            L.load_session_from_file(user, str(session_file))
            return f"cached-session ({user})"
        except Exception:
            pass

    if not pw:
        return f"anonymous ({user} set but no password)"

    try:
        L.login(user, pw)
        L.save_session_to_file(str(session_file))
        return f"fresh-login ({user})"
    except Exception as e:
        # IG often rejects programmatic login (especially for newer accounts
        # or any account with 2FA/challenges). Fall back to anonymous — works
        # fine for public profiles, which is what we scrape here.
        print(f"  [ig-login] fresh login failed ({type(e).__name__}); falling back to anonymous")
        return f"anonymous (login-rejected: {type(e).__name__})"


def _iter_recent_posts(
    L: instaloader.Instaloader,
    handle: str,
    max_posts: int,
    reels_only: bool = True,
) -> Iterator[instaloader.Post]:
    profile = instaloader.Profile.from_username(L.context, handle)
    count = 0
    for post in profile.get_posts():
        if count >= max_posts:
            return
        if reels_only and not post.is_video:
            continue
        yield post
        count += 1


def _shortcode_from_url(url: str) -> str | None:
    """Extract IG shortcode from a reel/post URL.
    e.g. https://www.instagram.com/reel/ABC123/ -> 'ABC123'
    """
    import re
    m = re.search(r"/(?:reel|p|tv)/([^/?\s]+)", url)
    return m.group(1) if m else None


def _ytdlp_download(url: str, out_dir: Path) -> dict[str, Any] | None:
    """Download a single reel via yt-dlp. Returns metadata dict on success."""
    import yt_dlp

    out_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
        "writeinfojson": True,
        "writesubtitles": False,
        "writethumbnail": True,
        "merge_output_format": "mp4",
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return {
                "shortcode": info.get("id") or _shortcode_from_url(url),
                "url": url,
                "is_video": True,
                "video_duration": info.get("duration"),
                "video_view_count": info.get("view_count"),
                "likes": info.get("like_count"),
                "comments": info.get("comment_count"),
                "date_utc": info.get("upload_date"),
                "caption": (info.get("description") or "")[:4000],
                "hashtags": [t for t in (info.get("tags") or []) if t],
                "local_dir": str(out_dir),
            }
    except Exception as e:
        return {"url": url, "error": f"yt-dlp: {type(e).__name__}: {str(e)[:200]}"}


def _harvest_from_url_list(handle: str, throttle_s: tuple[float, float]) -> list[dict[str, Any]] | None:
    """Read data/ig_harvest/<handle>/urls.txt; download each URL with yt-dlp.

    Returns None if the file doesn't exist (signaling: try profile walk).
    """
    url_file = HARVEST_DIR / handle / "urls.txt"
    if not url_file.exists():
        return None
    lines = [
        ln.strip()
        for ln in url_file.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    print(f"  [ig-urls] {url_file} -> {len(lines)} URLs to process")
    results = []
    for url in lines:
        sc = _shortcode_from_url(url) or url.replace("/", "_")[:20]
        target = HARVEST_DIR / handle / sc
        if (target / f"{sc}.mp4").exists():
            print(f"  [skip] {sc} already downloaded")
            continue
        print(f"  [fetch] {url}")
        r = _ytdlp_download(url, target)
        if r:
            r["handle"] = handle
            results.append(r)
        time.sleep(random.uniform(*throttle_s))
    return results


def harvest_handle(
    handle: str,
    *,
    max_posts: int = 12,
    reels_only: bool = True,
    throttle_s: tuple[float, float] = (4.0, 8.0),
) -> list[dict[str, Any]]:
    """Download recent posts from one handle, skipping already-harvested.

    Tries URL-list mode first, falls back to instaloader profile walk.
    """
    HARVEST_DIR.mkdir(parents=True, exist_ok=True)

    # Priority 1: URL list (works without IG auth)
    url_results = _harvest_from_url_list(handle, throttle_s)
    if url_results is not None:
        return url_results

    # Priority 2: instaloader profile walk (likely fails on modern IG)
    print(f"  [ig-fallback] no urls.txt for @{handle}; trying instaloader profile walk")
    L = _build_loader()
    mode = _login(L)
    print(f"  [ig-login] mode = {mode}")

    wm = _watermarks()
    last_seen = wm.get(handle, "")
    results: list[dict[str, Any]] = []
    newest_shortcode: str | None = None

    for post in _iter_recent_posts(L, handle, max_posts=max_posts, reels_only=reels_only):
        if newest_shortcode is None:
            newest_shortcode = post.shortcode
        if post.shortcode == last_seen:
            break  # caught up

        target_dir = HARVEST_DIR / handle / post.shortcode
        target_dir.mkdir(parents=True, exist_ok=True)

        try:
            L.download_post(post, target=Path(handle) / post.shortcode)
        except Exception as e:
            results.append(
                {"shortcode": post.shortcode, "error": f"{type(e).__name__}: {e}"}
            )
            continue

        results.append(
            {
                "shortcode": post.shortcode,
                "handle": handle,
                "url": f"https://www.instagram.com/p/{post.shortcode}/",
                "is_video": post.is_video,
                "video_duration": post.video_duration,
                "video_view_count": post.video_view_count,
                "likes": post.likes,
                "comments": post.comments,
                "date_utc": post.date_utc.isoformat() if post.date_utc else None,
                "caption": (post.caption or "")[:4000],
                "hashtags": list(post.caption_hashtags) if post.caption else [],
                "mentions": list(post.caption_mentions) if post.caption else [],
                "local_dir": str(target_dir),
            }
        )
        time.sleep(random.uniform(*throttle_s))

    if newest_shortcode:
        wm[handle] = newest_shortcode
        _save_watermarks(wm)

    # write run summary for this handle
    summary_path = HARVEST_DIR / handle / "_runs.jsonl"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with summary_path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "posts_harvested": len(results),
                    "shortcodes": [r.get("shortcode") for r in results],
                }
            )
            + "\n"
        )
    return results


def list_local_posts(handle: str) -> list[Path]:
    """List already-downloaded post directories for a handle, newest first."""
    root = HARVEST_DIR / handle
    if not root.exists():
        return []
    return sorted(
        [p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def load_post_meta(post_dir: Path) -> dict[str, Any] | None:
    """Read the instaloader-saved JSON metadata for a post dir."""
    for name in ("*.json.xz", "*.json"):
        for p in post_dir.glob(name):
            if p.suffix == ".xz":
                import lzma
                return json.loads(lzma.open(p).read().decode("utf-8"))
            return json.loads(p.read_text(encoding="utf-8"))
    return None


def local_video_path(post_dir: Path) -> Path | None:
    """Return the mp4 file inside a post dir, if any."""
    for p in post_dir.glob("*.mp4"):
        return p
    return None
