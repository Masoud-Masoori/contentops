"""Per-platform render & upload specs for ContentOps.

Each platform has different rules for aspect ratio, max duration, caption length,
hashtag count, and watermark visibility (TikTok strips visible @ tags via "ban
on watermarks from other apps" — so we use a SUBTLE bottom-right brand mark).

Used by:
  - video_render._finalize_per_platform() — copies/re-encodes final.mp4 into
    final.<platform>.mp4 with platform-specific overlays + duration trim.
  - dashboard publish queue — picks the right artifact per destination.

Add a new platform by appending to PLATFORMS dict and re-running render.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


PlatformId = Literal["tiktok", "instagram", "youtube", "linkedin", "x", "threads"]


@dataclass
class PlatformSpec:
    id: PlatformId
    name: str
    width: int
    height: int
    fps: int
    max_duration_s: float       # platform's hard limit (algorithm-friendly is often shorter)
    sweet_spot_s: tuple[float, float]  # algorithm-tested duration range for THIS niche/account
    max_caption_chars: int
    max_hashtags: int
    watermark_text: str          # bottom-right brand stamp; "" = no watermark
    watermark_opacity: float     # 0.0–1.0
    caption_style: str           # "hormozi" | "glassy" | "minimal" — preferred per platform
    safe_top_pct: float          # vertical % at top reserved for platform UI overlays (do NOT put captions here)
    safe_bottom_pct: float       # vertical % at bottom reserved (TikTok username tray, IG comments)
    audio_kbps: int
    notes: str = ""

    @property
    def safe_top_px(self) -> int:
        return int(self.height * self.safe_top_pct)

    @property
    def safe_bottom_px(self) -> int:
        return int(self.height * self.safe_bottom_pct)


# Brand handle is "@yourbrand" on every platform per operator decision 2026-05-07.
# TikTok strips visible cross-platform watermarks aggressively — keep it subtle (low opacity).
_BRAND = "@yourbrand"

PLATFORMS: dict[str, PlatformSpec] = {
    "tiktok": PlatformSpec(
        id="tiktok", name="TikTok",
        width=1080, height=1920, fps=30,
        max_duration_s=180.0, sweet_spot_s=(15.0, 45.0),
        max_caption_chars=2200, max_hashtags=8,
        watermark_text=_BRAND, watermark_opacity=0.45,  # subtle to avoid suppression
        caption_style="hormozi",
        safe_top_pct=0.08, safe_bottom_pct=0.18,        # TikTok UI eats more bottom space
        audio_kbps=128,
        notes="TikTok suppresses cross-platform watermarks. Keep it subtle. "
              "Hook in first 2s. Captions burned-in (TikTok auto-captions are inaccurate).",
    ),
    "instagram": PlatformSpec(
        id="instagram", name="Instagram Reels",
        width=1080, height=1920, fps=30,
        max_duration_s=90.0, sweet_spot_s=(15.0, 60.0),
        max_caption_chars=2200, max_hashtags=10,        # IG max 30 but engagement peaks at 8-12
        watermark_text=_BRAND, watermark_opacity=0.6,
        caption_style="hormozi",
        safe_top_pct=0.06, safe_bottom_pct=0.14,
        audio_kbps=128,
        notes="IG Reels favors 9:16 with audio-driven cuts. First-frame thumbnail matters. "
              "No URLs in caption (IG strips them from feed text).",
    ),
    "youtube": PlatformSpec(
        id="youtube", name="YouTube Shorts",
        width=1080, height=1920, fps=30,
        max_duration_s=60.0, sweet_spot_s=(30.0, 60.0),
        max_caption_chars=5000, max_hashtags=15,         # YT title+desc, hashtags drive search
        watermark_text=_BRAND, watermark_opacity=0.7,
        caption_style="glassy",                           # YT prefers measured / authoritative
        safe_top_pct=0.04, safe_bottom_pct=0.10,
        audio_kbps=192,
        notes="Shorts cap is 60s. Use #Shorts hashtag explicitly in description. "
              "URLs in description ARE clickable (drives traffic).",
    ),
    "linkedin": PlatformSpec(
        id="linkedin", name="LinkedIn",
        width=1080, height=1920, fps=30,                 # 9:16 supported, but 1:1 also works for feed
        max_duration_s=600.0, sweet_spot_s=(60.0, 180.0), # LI rewards LONGER content (SaaS/B2B)
        max_caption_chars=3000, max_hashtags=5,           # LI penalizes >5 hashtags
        watermark_text=_BRAND, watermark_opacity=0.7,
        caption_style="glassy",
        safe_top_pct=0.04, safe_bottom_pct=0.08,
        audio_kbps=192,
        notes="LinkedIn rewards educational depth + first-person commentary. "
              "Open with stat or claim, end with question. NO clickbait.",
    ),
    "x": PlatformSpec(
        id="x", name="X / Twitter",
        width=1080, height=1920, fps=30,                 # X also supports 16:9; 9:16 plays full-screen
        max_duration_s=140.0, sweet_spot_s=(20.0, 60.0),
        max_caption_chars=280, max_hashtags=3,            # X penalizes >3
        watermark_text=_BRAND, watermark_opacity=0.55,
        caption_style="minimal",
        safe_top_pct=0.05, safe_bottom_pct=0.08,
        audio_kbps=128,
        notes="X favors quick punchlines. Captions burned-in (X auto-captions weak). "
              "Reply-with-link is the play — keep main tweet under 240 char.",
    ),
    "threads": PlatformSpec(
        id="threads", name="Threads",
        width=1080, height=1920, fps=30,
        max_duration_s=300.0, sweet_spot_s=(20.0, 90.0),
        max_caption_chars=500, max_hashtags=5,
        watermark_text=_BRAND, watermark_opacity=0.55,
        caption_style="minimal",
        safe_top_pct=0.06, safe_bottom_pct=0.12,
        audio_kbps=128,
        notes="Threads is conversational. Drop hot take in caption, video supports it.",
    ),
}


def get(platform: str) -> PlatformSpec:
    """Return spec for a platform id. Raises KeyError on unknown id."""
    return PLATFORMS[platform.lower()]


def all_platforms() -> list[PlatformSpec]:
    return list(PLATFORMS.values())


def trim_to_max(duration_s: float, platform: str) -> float:
    """Cap duration to the platform's max. Returns the input duration unchanged
    if it's already within range."""
    spec = get(platform)
    return min(duration_s, spec.max_duration_s)


def fits_sweet_spot(duration_s: float, platform: str) -> bool:
    """True if the duration is in this platform's algorithm-tested sweet spot."""
    spec = get(platform)
    lo, hi = spec.sweet_spot_s
    return lo <= duration_s <= hi
