"""Influencer watchlist — Layer (Blueprint Part 11).

Watches configured creators' YouTube channels (via RSS), extracts transcripts
with yt-dlp (3-tier fallback: manual subs -> auto subs -> Whisper stub),
runs the local LLM to extract a content pattern (hook archetype, pacing,
emotional arc, CTA placement). Patterns land in data/learned_patterns/
as JSON files indexed by creator + video id.

When our script factory runs, it pulls top-3 relevant patterns as
in-context examples so we learn from what works.

Note: yt-dlp is an optional dependency. If not installed, the module
falls back to metadata-only pattern extraction (video title + description).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import feedparser
import yaml

from .llm import chat_json_fast as chat_json

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = Path(__file__).resolve().parent / "config" / "influencers.yaml"
PATTERNS_DIR = ROOT / "data" / "learned_patterns"
TRANSCRIPTS_DIR = ROOT / "data" / "transcripts"
WATERMARK_PATH = ROOT / "data" / "influencer_watermarks.json"

UA = {"User-Agent": "contentops/0.1 (+https://yourbrand)"}


def _load_cfg() -> dict[str, Any]:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def _watermarks() -> dict[str, str]:
    if WATERMARK_PATH.exists():
        return json.loads(WATERMARK_PATH.read_text(encoding="utf-8"))
    return {}


def _save_watermarks(wm: dict[str, str]) -> None:
    WATERMARK_PATH.parent.mkdir(parents=True, exist_ok=True)
    WATERMARK_PATH.write_text(json.dumps(wm, indent=2), encoding="utf-8")


def _channel_rss(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def fetch_channel(creator: dict[str, Any], max_videos: int = 5) -> list[dict[str, Any]]:
    """Return the newest video entries for one creator."""
    feed = feedparser.parse(_channel_rss(creator["channel_id"]), request_headers=UA)
    items = []
    for e in feed.entries[:max_videos]:
        vid = (e.get("yt_videoid") or "").strip()
        if not vid:
            continue
        items.append(
            {
                "creator": creator["name"],
                "lane": creator.get("lane", ""),
                "niches": creator.get("niches", []),
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": e.get("title", "").strip(),
                "published": e.get("published", ""),
                "description": (e.get("summary") or "")[:1500],
            }
        )
    return items


def _have_ytdlp() -> bool:
    return shutil.which("yt-dlp") is not None


def fetch_transcript(video_id: str) -> str | None:
    """3-tier fallback: manual subs -> auto subs -> None (stub for Whisper).

    Requires yt-dlp on PATH. If missing, returns None.
    """
    if not _have_ytdlp():
        return None
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    out_base = TRANSCRIPTS_DIR / video_id
    url = f"https://www.youtube.com/watch?v={video_id}"

    # tier 1: manual subs
    subprocess.run(
        ["yt-dlp", "--write-sub", "--skip-download", "--sub-format", "vtt",
         "--sub-lang", "en", "-o", str(out_base), url],
        capture_output=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # tier 2: auto subs
    vtt = next(TRANSCRIPTS_DIR.glob(f"{video_id}*.vtt"), None)
    if not vtt:
        subprocess.run(
            ["yt-dlp", "--write-auto-sub", "--skip-download", "--sub-format", "vtt",
             "--sub-lang", "en", "-o", str(out_base), url],
            capture_output=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        vtt = next(TRANSCRIPTS_DIR.glob(f"{video_id}*.vtt"), None)
    if not vtt:
        return None

    raw = vtt.read_text(encoding="utf-8", errors="ignore")
    # strip VTT headers + timecodes -> plain text
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("WEBVTT") or "-->" in line or line.isdigit():
            continue
        lines.append(line)
    return " ".join(lines)[:20000]  # cap at ~20k chars for LLM budget


PATTERN_SYSTEM = (
    "You analyze short-form and long-form video content to extract reusable "
    "creative patterns. Focus on what's transferable to a different topic."
)

PATTERN_USER_TEMPLATE = """Creator: {creator} (lane: {lane})
Title: {title}
Description: {description}

Transcript (may be empty):
{transcript}

Extract the content pattern. Respond as JSON with these fields:

{{
  "hook_archetype": "<one of: shocking_claim | contrarian | listicle | question | statement_then_reveal | personal_story | stat_reveal>",
  "hook_words": "<the literal first 10-15 words of the video if transcript available>",
  "structure": "<short description of 3-5 beat structure>",
  "pacing": "<fast | medium | slow> -- explain briefly",
  "cta_style": "<follow | comment | share | subscribe | dm_for_something | question_back_to_viewer>",
  "emotional_arc": "<curiosity->resolution | tension->release | setup->payoff | aspiration->permission>",
  "transferable_takeaway": "<one sentence — what someone else could copy into a different niche>"
}}"""


def extract_pattern(video: dict[str, Any], transcript: str | None) -> dict[str, Any]:
    user = PATTERN_USER_TEMPLATE.format(
        creator=video["creator"],
        lane=video["lane"],
        title=video["title"],
        description=video["description"][:500],
        transcript=(transcript or "[transcript unavailable — analyze from title+description]")[:6000],
    )
    try:
        r = chat_json(PATTERN_SYSTEM, user, max_tokens=1500, temperature=0.3)
    except Exception as e:
        r = {"error": f"{type(e).__name__}: {e}"}
    return r


def save_pattern(video: dict[str, Any], pattern: dict[str, Any]) -> Path:
    PATTERNS_DIR.mkdir(parents=True, exist_ok=True)
    safe_creator = "".join(c if c.isalnum() else "_" for c in video["creator"].lower())
    path = PATTERNS_DIR / f"{safe_creator}_{video['video_id']}.json"
    path.write_text(
        json.dumps(
            {
                "creator": video["creator"],
                "lane": video["lane"],
                "niches": video["niches"],
                "video_id": video["video_id"],
                "url": video["url"],
                "title": video["title"],
                "published": video["published"],
                "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "pattern": pattern,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def watch_all() -> list[dict[str, Any]]:
    """Scan all configured creators for new videos. Extract patterns for new ones.

    Returns a list of summary dicts {creator, new_videos_count, patterns_extracted}.
    """
    cfg = _load_cfg()
    settings = cfg.get("settings", {})
    max_videos = settings.get("max_videos_per_scrape", 5)
    watermarks = _watermarks()
    out = []
    for creator in cfg.get("creators", []):
        last_seen = watermarks.get(creator["name"], "")
        videos = fetch_channel(creator, max_videos=max_videos)
        new_videos = [v for v in videos if v["video_id"] != last_seen]
        patterns_extracted = 0
        for v in new_videos:
            transcript = fetch_transcript(v["video_id"])
            pattern = extract_pattern(v, transcript)
            save_pattern(v, pattern)
            patterns_extracted += 1
        if videos:
            watermarks[creator["name"]] = videos[0]["video_id"]
        out.append(
            {
                "creator": creator["name"],
                "new_videos": len(new_videos),
                "patterns_extracted": patterns_extracted,
            }
        )
    _save_watermarks(watermarks)
    return out


def list_patterns(limit: int = 20) -> list[dict[str, Any]]:
    if not PATTERNS_DIR.exists():
        return []
    files = sorted(PATTERNS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [json.loads(f.read_text(encoding="utf-8")) for f in files]


# ---------------------------------------------------------------------------
# Creator watchlist CRUD (used by the dashboard UI)
# ---------------------------------------------------------------------------

def list_creators() -> list[dict[str, Any]]:
    """Return all configured creators with their config fields."""
    cfg = _load_cfg() or {}
    return cfg.get("creators", [])


def add_creator(creator: dict[str, Any]) -> dict[str, Any]:
    """Append a new creator to influencers.yaml. Required: name. Optional:
    handle, channel_id, platform, lane, niches (list), notes.

    Returns the saved creator record.
    Idempotent on name + platform (won't duplicate).
    """
    cfg = _load_cfg() or {}
    creators = cfg.get("creators", [])
    name = (creator.get("name") or "").strip()
    if not name:
        raise ValueError("creator.name is required")

    platform = (creator.get("platform") or "youtube").strip().lower()
    # find existing by (name, platform)
    for i, c in enumerate(creators):
        if c.get("name", "").strip() == name and (c.get("platform") or "youtube").lower() == platform:
            creators[i] = {**c, **creator}
            cfg["creators"] = creators
            _save_cfg(cfg)
            return creators[i]

    record = {
        "name": name,
        "platform": platform,
        "handle": creator.get("handle", "").strip(),
        "channel_id": creator.get("channel_id", "").strip(),
        "lane": creator.get("lane", "").strip(),
        "niches": creator.get("niches", []) or [],
        "notes": creator.get("notes", "").strip(),
    }
    creators.append(record)
    cfg["creators"] = creators
    _save_cfg(cfg)
    return record


def remove_creator(name: str, platform: str = "youtube") -> bool:
    cfg = _load_cfg() or {}
    before = cfg.get("creators", [])
    after = [
        c for c in before
        if not (c.get("name", "").strip() == name.strip()
                and (c.get("platform") or "youtube").lower() == platform.lower())
    ]
    if len(after) == len(before):
        return False
    cfg["creators"] = after
    _save_cfg(cfg)
    return True


def creator_detail(name: str) -> dict[str, Any] | None:
    """Return one creator's config + their recent videos + extracted patterns.
    Used by the UI's creator drill-down view.
    """
    cfg = _load_cfg() or {}
    creator = next(
        (c for c in cfg.get("creators", []) if c.get("name", "").strip() == name.strip()),
        None,
    )
    if not creator:
        return None

    # Recent videos (if channel_id available)
    videos: list[dict[str, Any]] = []
    if creator.get("channel_id"):
        try:
            videos = fetch_channel(creator, max_videos=10)
        except Exception:
            videos = []

    # Patterns filtered to this creator
    safe = "".join(c if c.isalnum() else "_" for c in creator["name"].lower())
    patterns: list[dict[str, Any]] = []
    if PATTERNS_DIR.exists():
        for p in sorted(PATTERNS_DIR.glob(f"{safe}_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                patterns.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue

    return {"creator": creator, "recent_videos": videos, "patterns": patterns[:25]}


def _save_cfg(cfg: dict[str, Any]) -> None:
    """Write influencers.yaml back, preserving UTF-8 + block style."""
    CONFIG_PATH.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8",
    )
