"""Per-platform optimal posting time windows + anti-bot pacing rules.

Time windows below are baseline defaults informed by 2024-2026 industry analytics
(Sprout Social, Buffer, Hootsuite) for the AI/dev/tech audience — typical
engagement peaks during morning commute, lunch break, and evening unwind.
Times are in operator's local timezone (America/Toronto = EDT/EST).

DISCIPLINE:
  • Each platform has 2-4 daily windows. Posts MUST land inside one.
  • Each platform has min_gap_hours — no two posts to same account closer.
  • The day-planner combines these constraints with the daily quota (1 news +
    2 edu) and the per-render score to produce a concrete schedule.

OPERATOR TUNING:
  These windows should be refreshed every ~30 days based on actual analytics
  from each platform (X impressions by hour, IG insights timing chart, YT
  Studio analytics 'when your viewers are on YouTube'). The defaults are a
  starting point — replace with your account's measured peaks.
"""
from __future__ import annotations

# Day-level schedule: the 3 anchor slots the planner uses. Each slot is the
# earliest time a post can fire; the planner picks platforms whose window
# contains the slot (so e.g. YT can fire at the afternoon/evening slot but
# not the morning one).
DAILY_SLOTS = ("09:00", "13:00", "18:00")   # EDT/EST — operator local

# Per-platform windows (24-hour clock, local). Each window is (open, close).
# A post can fire inside any window. The planner picks ONE window per slot
# and dispatches there.
PLATFORM_WINDOWS: dict[str, list[tuple[str, str]]] = {
    # Windows widened 2026-05-31 so each DAILY_SLOT (09:00 / 13:00 / 18:00)
    # falls cleanly inside at least 2 platform windows — gives the planner
    # diversity for 2-platform fan-out per slot. Tighten back to narrower
    # ranges once analytics reveal the operator's actual hour-by-hour peaks.
    "x": [
        ("07:30", "10:30"),   # morning commute
        ("11:30", "14:00"),   # lunch
        ("16:30", "19:30"),   # evening commute home
    ],
    "instagram": [
        ("10:30", "14:00"),   # late morning + lunch (best for Reels mid-day)
        ("18:00", "21:30"),   # evening peak (highest engagement for Reels)
    ],
    "youtube": [
        ("13:00", "16:30"),   # afternoon — Shorts get steady plays
        ("19:00", "22:30"),   # evening prime
    ],
    "linkedin": [
        ("07:30", "10:30"),   # before work — highest B2B engagement
        ("11:30", "13:30"),   # lunch
        ("16:30", "18:30"),   # end-of-day check
    ],
    "threads": [
        ("10:00", "13:30"),
        ("14:30", "17:30"),
        ("18:30", "21:30"),
    ],
    "tiktok": [
        ("06:00", "10:30"),
        ("17:30", "23:00"),
    ],
}

# Anti-bot: minimum hours between posts to the SAME platform from the same
# account. Too-rapid posting triggers spam heuristics and shadow-bans.
# Numbers chosen to keep us at 1-2 posts/day per platform on a 3-post day.
PLATFORM_MIN_GAP_HOURS: dict[str, float] = {
    "x":         3.0,   # X tolerates several/day but cluster = shadow-ban risk
    "instagram": 4.0,   # IG explicitly recommends spreading Reels
    "youtube":   5.0,   # YT recency-weighting punishes back-to-back uploads
    "linkedin":  4.0,   # LI is the strictest — 1-2/day max
    "threads":   3.0,
    "tiktok":    6.0,   # TikTok's algo cools quickly on rapid-fire
}

# Per-platform daily caps (independent of the schedule's 3 slots). If the
# planner would assign a 4th post to a platform that's already at cap, it
# falls back to the next-priority platform.
PLATFORM_DAILY_CAP: dict[str, int] = {
    "x":         2,
    "instagram": 2,
    "youtube":   2,
    "linkedin":  1,
    "threads":   2,
    "tiktok":    1,
}

# Platforms ranked by reliability (highest first). The day-planner uses this
# to break ties when multiple platforms could take a slot — preferring the
# ones whose poster/verifier path is most stable.
PLATFORM_RELIABILITY_ORDER: tuple[str, ...] = (
    "instagram",   # share-click cascade landed 2026-05-31; most stable
    "youtube",     # uploads work; verifier has a false-positive bug but post lands
    "x",           # CDP path works; verifier sometimes false-negatives
    "threads",     # mostly broken (1/51 success rate in last 14d)
    "linkedin",    # Quill editor selector bug — blocked until fixed
    "tiktok",      # verify-step unreliable
)

# Hard-allowlist of platforms the planner is currently allowed to schedule.
# Edit this to flip a platform on/off without changing the order/window data.
# 2026-05-31: LinkedIn re-enabled — analysis showed 21/44 failures were
# verify-false-negative (post DID land, verifier missed it); 15/44 were the
# Quill-selector DOM mismatch, now widened to cover Lexical + aria-label
# fallback. Threads/TikTok remain disabled (Threads 1/51 success, TikTok
# verify-step still broken).
PLATFORMS_ENABLED: set[str] = {"instagram", "youtube", "x", "linkedin"}

# Lanes the planner draws from + their per-day quota. 2026-05-31 operator-set:
# "1 news 2 educational" — but flex down when approved score density is low.
LANE_DAILY_QUOTA: dict[str, int] = {
    "news":       1,
    "education":  2,
    "diagram":    2,   # treat diagram-explainer as education for quota purposes
    "security":   0,   # off by default — enable per operator preference
}

# Minimum score thresholds to qualify a render for posting. Below threshold,
# the slot stays EMPTY (we'd rather skip than post mediocre content).
MIN_SCORE_QUALIFY: float = 60.0      # below this → never queue
MIN_SCORE_3_POST_DAY: float = 80.0   # need at least one render >=80 for 3-post day
                                      # otherwise day defaults to 2 posts


def parse_hhmm(s: str) -> tuple[int, int]:
    """Parse '14:30' → (14, 30)."""
    h, m = s.split(":")
    return int(h), int(m)


def slot_is_in_window(slot_hhmm: str, window: tuple[str, str]) -> bool:
    """Return True if `slot_hhmm` falls inside the window [open, close)."""
    h, m = parse_hhmm(slot_hhmm)
    minutes = h * 60 + m
    oh, om = parse_hhmm(window[0])
    ch, cm = parse_hhmm(window[1])
    return (oh * 60 + om) <= minutes < (ch * 60 + cm)


def platforms_eligible_at(slot_hhmm: str) -> list[str]:
    """Return platforms whose at least one window contains `slot_hhmm`,
    ordered by PLATFORM_RELIABILITY_ORDER (most reliable first).

    Used by the planner to decide which platforms a given slot can fire to.
    """
    eligible: set[str] = set()
    for plat, wins in PLATFORM_WINDOWS.items():
        if plat not in PLATFORMS_ENABLED:
            continue
        for w in wins:
            if slot_is_in_window(slot_hhmm, w):
                eligible.add(plat)
                break
    return [p for p in PLATFORM_RELIABILITY_ORDER if p in eligible]


def lane_quota_for_day(*, scores: list[float]) -> dict[str, int]:
    """Decide today's quota based on score density. Returns lane → count.

    Rules:
      • Need ≥1 render at score ≥ MIN_SCORE_3_POST_DAY (80) for a 3-post day.
      • Otherwise: 2-post day if at least 2 renders ≥ MIN_SCORE_QUALIFY (60).
      • Otherwise: 1-post day if at least 1 render qualifies.
    """
    qualified = sorted([s for s in scores if s >= MIN_SCORE_QUALIFY], reverse=True)
    if len(qualified) >= 3 and qualified[0] >= MIN_SCORE_3_POST_DAY:
        return {"news": 1, "education": 2}
    if len(qualified) >= 2:
        return {"news": 1, "education": 1}
    if len(qualified) >= 1:
        return {"education": 1}
    return {}
