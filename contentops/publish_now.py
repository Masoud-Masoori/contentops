"""One-shot publisher: read approval-queue manifests + post to social.

For each render in data/motion_diagram_approval_queue/:
  1. Build per-platform captions from spec.title + subtitle + voiceover_script
  2. Pick the right MP4 (LinkedIn/Threads/X prefer 9:16; Instagram prefers 4:5;
     YouTube prefers 9:16 for Shorts)
  3. Call platform-specific post() with explicit user-approved intent
  4. Append to data/post_log.jsonl

Per CLAUDE.md house rules + operator approval (2026-05-14):
  - X, LinkedIn, Instagram, YouTube  : yellow-draft-then-proceed (allowed)
  - TikTok                            : orange-approve-only (skipped here)
  - DMs                               : never auto-send (not used)
  - Drop file data/SOCIAL_KILL_SWITCH to halt all posting immediately

Usage:
  python -m contentops.publish_now                              # publish all
  python -m contentops.publish_now --platforms x,linkedin       # subset
  python -m contentops.publish_now --render-id <id>             # single render
  python -m contentops.publish_now --dry-run                    # build captions only
"""
from __future__ import annotations

import argparse
import json
import os
import logging
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path as _PathForDotenv

# 2026-05-31 — explicit .env load. publish_now is often invoked as a subprocess
# from contentops.bat / scripts/fire_autoapply_linkedin.bat / the dashboard's
# /api/run-pipeline; if the parent process didn't load .env first, gates like
# X_API_DISABLED weren't being honored (X kept hitting the dead API path).
# This is idempotent (override=False) so it doesn't clobber already-set vars.
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(_PathForDotenv(__file__).resolve().parents[1] / ".env", override=False)
except Exception:
    pass
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.publish_now")

ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIR = ROOT / "data" / "motion_diagram_approval_queue"
POST_LOG = ROOT / "data" / "post_log.jsonl"
KILL_SWITCH = ROOT / "data" / "SOCIAL_KILL_SWITCH"

# 2026-05-26 — X removed from defaults per operator directive after the
# AutoAPPLY dispatch landed on help.x.com/forms/account-access/appeals.
# Account is in appeal-pending state — posting now risks a second suspension.
# Re-add "x" to this tuple ONLY after the operator manually verifies the
# appeal resolution AND clears the lockdown in data/SOCIAL_LOCKDOWN.json.
# Threads + TikTok also currently locked but the lockdown check handles them.
DEFAULT_PLATFORMS = ("linkedin", "instagram", "youtube", "tiktok", "threads")
# 2026-05-21: TikTok RE-ENABLED. Caption selector fixed (TikTok migrated
# from "editor-kit" to Draft.js — new selector is .public-DraftEditor-content).
# Post button also pinned to data-e2e="post_video_button" (more stable than
# text-matching). If TikTok breaks again, set SKIP_PLATFORMS = ("tiktok",).
SKIP_PLATFORMS: tuple[str, ...] = ()

# 2026-05-22 — website URL appended to captions when char budget allows.
# Per platform: X tight (280), Threads tight (500), others generous. The
# helper below returns the URL string with leading newline IF it fits;
# returns empty string otherwise. Auto-linkified on every platform.
WEBSITE_URL = "https://yourbrand/"


def _website_suffix_if_fits(current_text: str, max_chars: int) -> str:
    """Return '\\n\\n<url>' if it fits inside max_chars; else ''."""
    if not WEBSITE_URL:
        return ""
    suffix = f"\n\n{WEBSITE_URL}"
    if len(current_text) + len(suffix) <= max_chars:
        return suffix
    return ""


# ── Cross-account tags (2026-05-21, REVISED) ───────────────────────────────
# Posts now land on the FOUNDER'S PERSONAL accounts (more reach) and @-mention
# the brand entity (so brand-page followers see it too).
#
#   X        : posts to @yourbrand; append "@youraccount" so the founder's
#              personal account gets the notification + can re-quote.
#   LinkedIn : posts to PERSONAL feed (linkedin.com/in/youraccount-masoori, 2,332
#              followers — 230x reach of the 10-follower Your Brand page). The
#              composer @-mentions "Your Brand Technologies" via real typeahead
#              dropdown so the company page also gets surfaced.
#   Threads  : posts to @yourbrand (no personal Threads handle yet).
#   IG / YT  : posts to @yourbrand (no personal handles to cross-tag).
#
# Override via env vars:
#   X_PERSONAL_HANDLE         (default: "youraccount")
#   LINKEDIN_PERSONAL_MENTION (default: "Your Brand Technologies" — typeahead query)
#   LINKEDIN_COMPANY_ADMIN_URL (unset → personal-feed entry; set to admin URL
#                              to revert to company-page posting)
import os as _os
X_PERSONAL_HANDLE = _os.environ.get("X_PERSONAL_HANDLE", "youraccount")
LINKEDIN_PERSONAL_MENTION = _os.environ.get("LINKEDIN_PERSONAL_MENTION", "Your Brand Technologies")
# 2026-05-25 — Instagram personal handle for cross-tagging.
# IG handles use a DOT separator (youraccount), unlike X which uses underscore
# (youraccount). Same person, different platform conventions.
# Threads is a Meta product and uses the SAME IG handle (no separate Threads
# username), so this @-mention works on both platforms.
# The mention appears in the caption body as plain text `@youraccount`;
# IG auto-linkifies it → tagged user gets a notification + can quote-share.
IG_PERSONAL_HANDLE = _os.environ.get("IG_PERSONAL_HANDLE", "youraccount")


def _truncate(text: str, limit: int, suffix: str = "...") -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(suffix)].rstrip() + suffix


# 2026-05-26 — TWO-TIER DEDUP (B+Practical+C, operator-approved 2026-05-26).
#
# The flaw in the prior design: ONE frozenset blocked both real-success and
# transient-failure statuses, so a single auth-error or silent-fail
# permanently exiled the (render, platform) pair from ever retrying.
#
# Split into two tiers:
#   HARD-BLOCK     → real success. Re-dispatch = duplicate post. Block forever.
#   RETRY-ELIGIBLE → failure. Could be transient (auth, modal race, platform
#                    hiccup). Block ONLY until the per-attempt backoff window
#                    elapses, then allow another try. After MAX_RETRIES it
#                    becomes permanently_failed (still allow manual force-retry).
#
# Backoff ladder (conservative — Q1 of operator decision matrix):
#   attempt 1 → 0h    (first try, no wait)
#   attempt 2 → 4h    (after 1st failure)
#   attempt 3 → 24h   (after 2nd failure)
#   attempt 4 → 72h   (after 3rd failure)
#   attempt 5+        permanently_failed (manual force-retry only)
#
# Coverage definition for the 24h archive sweep (Q2 — Practical):
#   A platform is "covered" if there's a HARD-BLOCK entry.
#   A render is "fully_covered" when ALL 6 platforms (x, threads, linkedin,
#   instagram, youtube, tiktok) are covered. Archive 24h after fully_covered.

_HARD_BLOCK_STATUSES = frozenset({
    "posted",              # Verified post on platform — never retry.
    "posted_text_only",    # Text posted (media skipped). Re-fire = duplicate.
    "upload_no_publish",   # YT draft uploaded but publish click failed.
                           # Treat as success for dedup — re-uploading creates
                           # duplicate drafts that YT counts toward channel quota.
    # 2026-06-02 — verify_failed + unknown PROMOTED to hard-block. Root cause of
    # the operator's duplicate complaint: the X/IG/YT verifiers false-negative
    # (the post LANDS but the feed/grid lags past the 90s verify window), the
    # post was marked verify_failed → a later run saw "not confirmed" and
    # RE-POSTED it → duplicate. A submitted post almost always lands; a duplicate
    # is far worse than a (rare) unverified-but-real post. The SUBMIT happened
    # (we clicked Post + screenshotted), so we treat these as done. If a post
    # truly didn't land, the operator can manually re-fire that one render.
    "verify_failed",       # Submit clicked cleanly; verifier couldn't confirm in 90s.
    "unknown",             # Modal closed but status unclassified — treat as landed.
})

_RETRY_ELIGIBLE_STATUSES = frozenset({
    "failed",              # Generic RuntimeError. Could be transient (network,
                           # timeout) or platform-side (rate limit, content
                           # rejected). 4h/24h/72h backoff is the safe ladder.
    "failed_modal_open",   # X / Threads silent-fail (compose modal didn't
                           # close). The submit did NOT complete — safe to retry.
    "wrong_account",       # Posted from the wrong session. Re-login fixes it.
    "needs_relogin",       # Explicit "you're signed out" signal — post didn't land.
    "chrome_down",         # CDP/Chrome was down — the post never even attempted.
})

# Aggregate of every counted status (kept for any caller that still wants
# the legacy "did we attempt this at all?" semantic — e.g. cap counting in
# nightly_publisher). Same as old _DEDUP_COUNTED_STATUSES.
_DEDUP_COUNTED_STATUSES = _HARD_BLOCK_STATUSES | _RETRY_ELIGIBLE_STATUSES


def _status_hard_blocks(platform: str, status: str | None) -> bool:
    """Return True when a status should block future dispatch forever.

    LinkedIn is the exception: its verifier was checking the wrong surface
    (company page only) and recent live evidence showed verify_failed can mean
    "not visible anywhere". Keep other platforms hard-blocked to prevent
    duplicate reposts after verifier lag.
    """
    if status == "verify_failed" and platform in {"linkedin", "linkedin_company"}:
        return False
    return status in _HARD_BLOCK_STATUSES


def _status_retry_eligible(platform: str, status: str | None) -> bool:
    if status == "verify_failed" and platform in {"linkedin", "linkedin_company"}:
        return True
    return status in _RETRY_ELIGIBLE_STATUSES

# Conservative backoff (B). Index = attempt number completed. Element = hours
# to wait BEFORE the next attempt. attempts_so_far=0 → wait 0h before #1.
_RETRY_BACKOFF_HOURS = [0, 4, 24, 72]
_MAX_RETRIES = len(_RETRY_BACKOFF_HOURS)  # i.e. 4 total attempts allowed


def _dispatch_state(render_id: str, platform: str) -> dict:
    """Compute current (render_id, platform) dispatch state from post_log.jsonl.

    Returns a dict with keys:
      hard_blocked     bool — a real-success row exists → block forever
      retry_attempts   int  — count of RETRY-ELIGIBLE rows
      last_attempt_at  datetime|None — timestamp of the latest counted row
      last_status      str|None
      next_retry_at    datetime|None — when retry becomes eligible (utc)
      blocked          bool — True if dispatch should be refused right now
      reason           str  — human-readable explanation

    Why this exists (vs the old bool _already_dispatched):
      • Coverage ledger uses hard_blocked to score per-platform completion.
      • Dashboard uses next_retry_at to show "retries in 4h".
      • Force-retry CLI / FORCE_REDISPATCH env can override `blocked`.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    out = {
        "hard_blocked": False,
        "retry_attempts": 0,
        "last_attempt_at": None,
        "last_status": None,
        "next_retry_at": None,
        "blocked": False,
        "reason": "never_attempted",
    }
    if not POST_LOG.exists():
        return out

    rid_target = render_id.strip().lower()
    try:
        for line in POST_LOG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("platform") != platform:
                continue
            status = r.get("status")
            if status not in _DEDUP_COUNTED_STATUSES:
                continue
            rd = (r.get("render_dir") or "")
            rd_basename = rd.replace("\\", "/").rstrip("/").split("/")[-1]
            if rd_basename.lower() != rid_target:
                continue
            # Matched row — update aggregate
            ts_raw = r.get("timestamp") or ""
            try:
                ts = _dt.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=_tz.utc)
            except Exception:
                ts = None
            if _status_hard_blocks(platform, status):
                out["hard_blocked"] = True
                if ts:
                    out["last_attempt_at"] = ts
                out["last_status"] = status
            elif _status_retry_eligible(platform, status):
                out["retry_attempts"] += 1
                if ts and (out["last_attempt_at"] is None or ts > out["last_attempt_at"]):
                    out["last_attempt_at"] = ts
                    out["last_status"] = status
    except Exception:
        # Fail-open: corrupted log line shouldn't block dispatch
        return out

    # Decide blocked + reason
    if out["hard_blocked"]:
        out["blocked"] = True
        out["reason"] = f"hard_block:{out['last_status']}"
        return out

    if out["retry_attempts"] == 0:
        # No counted rows — never attempted
        return out

    # We're in retry-land. Check max + backoff.
    if out["retry_attempts"] >= _MAX_RETRIES:
        out["blocked"] = True
        out["reason"] = f"permanently_failed:{out['retry_attempts']}_attempts"
        return out

    # Compute next_retry_at = last_attempt_at + backoff[attempts_so_far]
    if out["last_attempt_at"] is not None:
        wait_h = _RETRY_BACKOFF_HOURS[out["retry_attempts"]]
        nra = out["last_attempt_at"] + _td(hours=wait_h)
        out["next_retry_at"] = nra
        now_utc = _dt.now(_tz.utc)
        if now_utc < nra:
            remaining = nra - now_utc
            out["blocked"] = True
            out["reason"] = (
                f"backoff:attempt_{out['retry_attempts']}_of_{_MAX_RETRIES},"
                f"next_retry_in_{int(remaining.total_seconds()//60)}min"
            )
            return out
    # Backoff elapsed → retry window is open
    out["reason"] = f"retry_window_open:attempt_{out['retry_attempts']+1}_of_{_MAX_RETRIES}"
    return out


def _already_dispatched(render_id: str, platform: str) -> bool:
    """Legacy bool shim for the belt-and-braces dedup guard.

    Returns True if dispatch should be refused right now (either a real
    success exists or we're inside a retry-backoff window).

    Honors the FORCE_REDISPATCH env var: if it equals the render_id (case-
    insensitive), the guard always returns False so operator can manually
    punt a stuck render back into the queue from the dashboard.
    """
    state = _dispatch_state(render_id, platform)
    force = (os.environ.get("FORCE_REDISPATCH") or "").strip().lower()
    # FORCE only punts past a backoff window — NEVER overrides a hard-block
    # (real posted / verify_failed). A posted platform is never re-fired.
    if force and force == render_id.strip().lower() and not state["hard_blocked"]:
        log.warning(f"FORCE_REDISPATCH=={render_id} — backoff bypassed (hard-block still honored)")
        return False
    return state["blocked"]


def _hashtags_for_spec(spec: dict) -> list[str]:
    """Niche-aware hashtag set.

    2026-05-25 (OPERATOR DIRECTIVE, FINAL): brand hashtag is "#Your Brand" —
    the SAME string as the brand name with the hyphen preserved.
    Operator chose this over the #MasAITech / #MasAIco alternatives I
    proposed: "those other # is for other companies".

    KNOWN PARSER BEHAVIOR (NOT A BUG, IT'S THE CHOSEN TRADE-OFF):
      X / Instagram / LinkedIn / Threads / TikTok all parse "#Your Brand" as
      "#Mas" (clickable hashtag) followed by literal text "-AI" (plain).
      So the clickable hashtag will be "#Mas" — generic — and we lose
      hashtag-search discoverability for the brand. In exchange the visible
      caption text reads "#Your Brand", which is the operator's brand identity
      and what matters more to them.

    DO NOT change this back to #MasAITech / #MasAIco without an explicit
    operator override. Brand integrity > tag discoverability is the call.
    """
    niche = (spec.get("niche") or "").lower()
    layout = (spec.get("layout") or "").lower()
    title_lower = (spec.get("title") or "").lower()
    tags = ["#AI", "#AIAgents"]
    if "rag" in title_lower:           tags.append("#RAG")
    if "fine-tun" in title_lower:      tags.append("#FineTuning")
    if "prompt" in title_lower:        tags.append("#PromptEngineering")
    if "claude" in title_lower:        tags.append("#Claude")
    if "anthropic" in title_lower:     tags.append("#Anthropic")
    if "gemini" in title_lower:        tags.append("#Gemini")
    if "openai" in title_lower:        tags.append("#OpenAI")
    if niche == "cybersecurity":       tags.extend(["#AISecurity", "#Cybersecurity"])
    if layout == "system_architecture": tags.append("#AIArchitecture")
    if layout == "threat_path":        tags.append("#ThreatModeling")
    # Brand tag (last, so dedupe puts it at end where social UIs render it)
    tags.append("#Your Brand")
    # 2026-05-25 — allow per-render extra hashtags via spec.extra_hashtags
    # Useful for one-off content (e.g. Career OPS demo wants #JobSearch
    # #AIAgent #BuildInPublic) without polluting the niche-keyword map.
    # Merged BEFORE dedupe so the order is title-keyword tags → extras → brand.
    extra = spec.get("extra_hashtags") or []
    if isinstance(extra, list):
        # Insert before the brand tag so brand stays at the visual end
        brand_tags = ["#Your Brand"]
        tags = [t for t in tags if t not in brand_tags] + list(extra) + brand_tags
    # Dedupe preserve-order
    seen = set(); out = []
    for t in tags:
        if t.lower() not in seen:
            out.append(t); seen.add(t.lower())
    return out


def _clean_text_for_post(s: str) -> str:
    """Normalize a caption fragment for platform posting.

    2026-05-15 -- YouTube's description field rejects strings containing
    `->` ASCII arrows as part of its anti-injection validation (aria-invalid
    fires on the textbox, Details stage stuck at state='error'). Operator
    caught this when a YT upload froze at Details with no specific error.
    Replace `->` with `→` (unicode right arrow). Same fix is safe
    for X / LinkedIn / Threads / IG.
    """
    if not s:
        return s
    out = s.replace("->", "→").replace("-->", "→").replace("==>", "⇒")
    # Collapse any 3+ consecutive newlines to 2 (visual cleanup)
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    # 2026-06-03 — operator HARD rule: NO em-dash anywhere audience-facing.
    from contentops.dashes import strip_emdash
    return strip_emdash(out.strip())


# 2026-05-25 — BRAND-VOICE FILTER. Operator's standing positioning:
# Your Brand ships GENERATIVE AI with VISION — not chatbots, not generic agents.
# Captions that say "It's a bot" or "It's an AI agent" leak the wrong frame.
# This filter is applied to EVERY caption fragment before assembly.
#
# Rules:
#   1. Standalone "bot" / "bots" (with word boundaries) → "agent" / "agents".
#      Phrases like "not a bot" → "not just an agent" so the contrarian
#      framing is preserved.
#   2. "AI agent" (alone) → "AI agent with vision" — only on FIRST mention
#      per fragment so we don't spam the phrase.
#   3. "chatbot" / "chat bot" → "generative AI" (we explicitly reject the
#      chatbot framing).
#
# This runs on hook + body + cta separately so each gets the boost once.
import re as _re_voice
def _enforce_brand_voice(text: str, first_mention_boost: bool = True) -> str:
    """Re-shape caption text to match the 'Generative AI with vision' frame.

    Args:
      text: raw caption fragment
      first_mention_boost: if True, expand the first 'AI agent' to
        'AI agent with vision'. Set False for follow-up fragments so the
        phrase appears at most once per platform caption.

    Returns the rewritten text. Idempotent — re-running on already-shaped
    text is a no-op.
    """
    if not text:
        return text
    out = text
    # 1) Reject "chatbot" framing
    out = _re_voice.sub(r"\bchat[ -]?bots?\b", "generative AI", out, flags=_re_voice.IGNORECASE)
    # 2) Reframe "not a bot" / "not just a bot" → preserve contrarian, drop "bot"
    out = _re_voice.sub(
        r"\bnot (?:just )?an? bot\b",
        "not just an agent",
        out, flags=_re_voice.IGNORECASE,
    )
    out = _re_voice.sub(
        r"\bnot (?:just )?a job[ -]?apply bot\b",
        "not just a job-apply agent",
        out, flags=_re_voice.IGNORECASE,
    )
    # 3) Standalone "bot" / "bots" → "agent" / "agents" (word-boundary safe)
    out = _re_voice.sub(r"\bbots\b", "agents", out, flags=_re_voice.IGNORECASE)
    out = _re_voice.sub(r"\bbot\b", "agent", out, flags=_re_voice.IGNORECASE)
    # 4) Boost first 'AI agent' → 'AI agent with vision', UNLESS the text
    # already carries a vision-cue phrase (with eyes / that sees / vision-
    # capable / generative AI with vision / etc.) — otherwise we'd land at
    # awkward "AI agent with vision with eyes". The cue list is intentionally
    # conservative so the boost still fires on neutral text like "Built an
    # AI agent that opens LinkedIn".
    vision_cues = (
        "with vision", "with eyes", "that sees", "that see ",
        "vision-capable", "vision capable", "sees every", "sees the",
        "reads the", "understands the", "generative ai",
    )
    out_lower = out.lower()
    has_vision_cue = any(cue in out_lower for cue in vision_cues)
    if first_mention_boost and not has_vision_cue:
        out = _re_voice.sub(
            r"\b(an?\s+AI\s+agent)\b",
            r"\1 with vision",
            out, count=1, flags=_re_voice.IGNORECASE,
        )
    return out


def _series_label(spec: dict) -> str:
    """Build the series prefix string (e.g. 'Q8' or 'System Design Series · 9').

    2026-05-25 — modeled on @kodekloud (Q8) + @__howitworks_ ("System Design
    Series - 9"). Both creators use a numbered prefix to drive retention
    loops: viewers binge prior episodes once they see "#9" implies #1-#8
    exist. We adopt the same pattern.

    Spec contract — set EITHER:
      spec.series_label = "Q8"                  (literal prefix)
      OR
      spec.series_name = "System Design Series"
      spec.series_episode = 9                   (int) → "System Design Series · 9"

    Returns empty string when neither is set (no series prefix appended).
    """
    label = (spec.get("series_label") or "").strip()
    if label:
        return label
    name = (spec.get("series_name") or "").strip()
    ep = spec.get("series_episode")
    if name and ep is not None:
        try:
            return f"{name} · {int(ep)}"
        except (TypeError, ValueError):
            return name
    return ""


def _strip_third_party_links(caption: str) -> str:
    """Remove bare 'Source: <url>' attribution lines + any non-Your Brand third-party URL
    from a SOCIAL caption.

    2026-06-03 (operator): a LinkedIn post went out as a LINK-SHARE of the substack
    article the video was derived from (rakiabensassi.substack.com) — the bare
    'Source: <url>' line in caption.md unfurled into a link CARD that promotes the
    source and drives the brand's own audience away, instead of showing the video.
    Social captions must not contain third-party links. Your Brand's own links (yourbrand)
    are preserved.
    """
    import re as _re
    kept: list[str] = []
    for ln in caption.splitlines():
        low = ln.lower()
        # Drop explicit attribution/credit lines unless they point at yourbrand.
        if _re.match(r"\s*(source|via|credit|read more|full article|original article|read the full)\b\s*[:\-]", low):
            if "yourbrand" in low:
                kept.append(ln)
            continue
        # Strip any inline bare URL that isn't a Your Brand link.
        ln2 = _re.sub(r"https?://\S+",
                      lambda m: m.group(0) if "yourbrand" in m.group(0).lower() else "",
                      ln)
        kept.append(ln2.rstrip())
    text = "\n".join(kept)
    text = _re.sub(r"\n{3,}", "\n\n", text).strip()  # collapse blank runs left by removal
    return text


def build_caption(spec: dict, platform: str) -> str:
    """Per-platform caption from spec title + subtitle + voiceover + hashtags.

    2026-05-21: schema fallback. The motion_diagram / remotion_linkedin_arch
    templates write `voiceover` (string) and `caption_hook` / `caption_cta`
    keys, NOT the legacy `voiceover_script` + `elements[cta_overlay]` schema.
    Without this fallback chain, the agentic renders produced near-empty
    captions (operator saw "🚀 title\n\n\n\nWhat's your take?\n\n#AI" on
    LinkedIn — body missing entirely). Order: new schema → legacy → empty.

    2026-05-25: series prefix. If spec.series_label or series_name/episode
    is set, the prefix is woven into the title. e.g. title "Image Upload
    Pipeline" with series_label="Q8" → "Q8 — Image Upload Pipeline".

    2026-06-02: pre-built caption short-circuit. When the render dir only had
    caption.md (agentic-staged renders — see publish_render fallback), spec
    carries `_prebuilt_caption` = the full ready-to-post text. Return it
    verbatim; it's already hook + bullets + CTA + source + hashtags. Platform
    length trimming still applies below for X's 280-char limit.
    """
    prebuilt = spec.get("_prebuilt_caption")
    if prebuilt:
        # 2026-06-03 — strip third-party 'Source: <url>' links so the post is about
        # OUR video, not a reshare of the source article (operator caught a LinkedIn
        # post that unfurled the substack source into a link card). Then strip
        # em-dashes (operator HARD rule — AI-content tell).
        from contentops.dashes import strip_emdash
        prebuilt = strip_emdash(_strip_third_party_links(prebuilt))
        # X has a hard 280-char limit; everything else takes the full caption.
        if platform == "x" and len(prebuilt) > 280:
            # Trim to the first paragraph(s) that fit, keeping it clean.
            trimmed = prebuilt[:277].rsplit("\n", 1)[0].rstrip()
            return (trimmed[:277] + "...") if len(trimmed) > 277 else trimmed
        return prebuilt

    raw_title = _clean_text_for_post((spec.get("title") or ""))
    series_pfx = _series_label(spec)
    if series_pfx and raw_title:
        title = f"{series_pfx}: {raw_title}"  # colon, not em-dash (operator rule)
    elif series_pfx:
        title = series_pfx
    else:
        title = raw_title
    subtitle = _clean_text_for_post((spec.get("subtitle") or ""))
    # voiceover_script (legacy) -> voiceover (new) -> marketing.body (newest)
    vo_raw = (
        spec.get("voiceover_script")
        or spec.get("voiceover")
        or (spec.get("marketing", {}) or {}).get("body")
        or ""
    )
    vo = _clean_text_for_post(vo_raw)
    tags = _hashtags_for_spec(spec)

    # Hook: prefer spec.caption_hook → marketing.hook → first sentence of vo
    explicit_hook = _clean_text_for_post(
        spec.get("caption_hook") or (spec.get("marketing", {}) or {}).get("hook") or ""
    )

    # CTA: spec.caption_cta → marketing.cta → cta_overlay element → default
    cta_text = _clean_text_for_post(
        spec.get("caption_cta") or (spec.get("marketing", {}) or {}).get("cta") or ""
    )
    if not cta_text:
        for el in spec.get("elements", []):
            if el.get("type") == "cta_overlay":
                raw = _clean_text_for_post((el.get("text") or ""))
                cta_text = raw.rstrip(" ?") + "?"
                break

    # 2026-05-21: voiceover may ALREADY end with the CTA sentence (the
    # Hormozi-structured spec planner emits "body + payoff + cta" as one
    # continuous voiceover_text). When the spec separately provides
    # caption_cta, appending it below the body produces a duplicate line:
    #
    #   ...Comment below.
    #
    #   Comment below.
    #
    # Operator saw this in li_post_caption_stage_1779409342.png. Fix: drop
    # cta_text if the voiceover already ends with it (substring match,
    # case-insensitive, last sentence only).
    if cta_text and vo:
        last_sentence = vo.rstrip(" .?!").split(".")[-1].strip().rstrip("?!").lower()
        cta_core = cta_text.rstrip(" ?!").lower()
        if cta_core and last_sentence and (
            cta_core in last_sentence or last_sentence in cta_core
        ):
            cta_text = ""  # already in body, don't repeat

    if platform == "x":
        # X / Twitter: 280 char hard limit.
        # 2026-05-21: append @youraccount so the founder's personal
        # account gets pinged + can re-quote. X auto-linkifies plain @-text.
        # 2026-05-22: also append yourbrand URL when budget allows.
        # 2026-05-25: brand-voice filter + final-length assertion. After
        # an operator screenshot showed -116 char overflow (the compose-
        # accumulation bug, fixed separately in post_x), we additionally
        # tightened the length math so the FINAL string is ALWAYS ≤ 280,
        # not just the pre-URL body. Belt-and-suspenders.
        hook_raw = explicit_hook or (vo.split(".")[0].strip() if vo else title)
        hook = _enforce_brand_voice(hook_raw.rstrip(".!?"), first_mention_boost=True)
        line2 = _enforce_brand_voice(cta_text or subtitle, first_mention_boost=False)
        # 2026-05-25 — X is tight on chars (280 limit). Previously we used
        # `tags[:3]` which dropped #Your Brand (brand tag lives at end of list).
        # Operator: brand tag MUST appear on every post. Pin #Your Brand first,
        # then fill remaining slots with up-to-2 niche tags.
        BRAND_TAG = "#Your Brand"
        non_brand = [t for t in tags if t.lower() != BRAND_TAG.lower()]
        x_tags = [BRAND_TAG] + non_brand[:2]
        tag_str = " ".join(x_tags)
        personal = f"@{X_PERSONAL_HANDLE}" if X_PERSONAL_HANDLE else ""
        # Reserve "\n\n@handle" and "\n\n<url>" (each = 2 newlines + content).
        mention_reserved = (len(personal) + 2) if personal else 0
        url_reserved = (len(WEBSITE_URL) + 2) if WEBSITE_URL else 0
        body = f"{hook}.\n\n{line2}\n\n{tag_str}".strip()
        body = _truncate(body, 280 - mention_reserved - url_reserved)
        # Append URL first, then mention (URL above → mention is the last line)
        body = f"{body}\n\n{WEBSITE_URL}" if WEBSITE_URL else body
        if personal:
            body = f"{body}\n\n{personal}"
        # FINAL HARD CHECK — never let a budget miscount push the body over 280.
        # If somehow over (e.g. URL grew, mention grew, future maintainer
        # tweaked reservation math), trim from the TAGS region first (least
        # impactful) — but if even that doesn't fit, hard-truncate the whole
        # thing and log a loud warning so the next session sees the leak.
        if len(body) > 280:
            log.warning(f"X caption length {len(body)} > 280 after assembly; emergency truncate")
            body = body[:277].rstrip() + "..."
        return body

    if platform == "linkedin":
        # LinkedIn: long-form thought-leadership. 3000 char limit.
        # Layout: title hook, body, CTA, website, hashtags.
        # 2026-05-25 — brand-voice filter applied to vo + cta so "bot" never
        # leaks into a thought-leadership post.
        body_lines = [
            f"🚀 {title}",
            "",
            _enforce_brand_voice(vo, first_mention_boost=True),
            "",
            _enforce_brand_voice(cta_text or "What's your take?", first_mention_boost=False),
            "",
            WEBSITE_URL,
            "",
            " ".join(tags[:10]),
        ]
        return _truncate("\n".join(body_lines), 3000)

    if platform == "instagram":
        # Instagram: 2200 char limit but high-engagement under 500.
        # IG renders URLs as clickable on personal profiles only — on a brand
        # page (like @yourbrand) IG strips the underline but they're still
        # selectable + copy-able. Worth including as a brand-trust signal.
        # 2026-05-25 — IG cross-tag @youraccount (operator's personal IG).
        # Appears on its own line above the hashtags so eye lands on it.
        # IG auto-linkifies @-mentions, so the tagged user gets a notification
        # and can quote-share to their feed/story.
        hook_raw = explicit_hook or (vo.split(".")[0].strip() if vo else title)
        hook = _enforce_brand_voice(hook_raw.rstrip(".!?"), first_mention_boost=True)
        personal_ig = f"@{IG_PERSONAL_HANDLE}" if IG_PERSONAL_HANDLE else ""
        body_lines = [
            f"{title} →",
            "",
            hook + ".",
            "",
            _enforce_brand_voice(cta_text or "Drop your take 👇", first_mention_boost=False),
            "",
            WEBSITE_URL,
            "",
            personal_ig,           # @youraccount cross-tag
            "",
            " ".join(tags[:15]),
        ]
        return _truncate("\n".join(line for line in body_lines if line is not None), 2200)

    if platform == "youtube":
        # YouTube Shorts: title (100 char) + description.
        # 2026-05-15 -- dedupe CTA: if vo already ends with the cta_text
        # (or close variant), don't repeat it. Operator caught duplicate
        # "Should every AI agent have a permission firewall?" lines in YT
        # description. Also ensure hashtags are on their own line with a
        # blank line above, otherwise YT description validator flags
        # `firewall?#AI` jammed-against-question-mark patterns.
        cta = _enforce_brand_voice(cta_text or "What's your take?", first_mention_boost=False)
        vo_clean = _enforce_brand_voice(vo, first_mention_boost=True).rstrip()
        # If the last sentence of voiceover already asks the same CTA, drop it
        last_sentence = vo_clean.split(".")[-1].strip().rstrip("?")
        cta_core = cta.rstrip("?").strip()
        if cta_core and last_sentence and (
            cta_core.lower() in last_sentence.lower()
            or last_sentence.lower() in cta_core.lower()
        ):
            cta = ""  # already in vo, don't repeat
        body_lines = [
            title,
            subtitle if subtitle else "",
            "",
            vo_clean,
            "",
            cta,
            "",
            WEBSITE_URL,
            "",
            " ".join(tags),  # always on own line, blank line above
        ]
        return _truncate("\n".join(filter(None, body_lines)), 5000)

    if platform == "threads":
        # Threads: 500 char limit; conversational like X.
        # Budget URL+hashtags+personal-mention carefully. Threads runs on
        # Instagram handles (no separate username), so @youraccount
        # works here too — same handle as IG, same notification path.
        hook_raw = explicit_hook or (vo.split(".")[0].strip() if vo else title)
        hook = _enforce_brand_voice(hook_raw.rstrip(".!?"), first_mention_boost=True)
        cta_or_sub = _enforce_brand_voice(cta_text or subtitle, first_mention_boost=False)
        # 2026-05-25 — pin #Your Brand first so it survives the 500-char budget.
        BRAND_TAG = "#Your Brand"
        non_brand = [t for t in tags if t.lower() != BRAND_TAG.lower()]
        tag_str = " ".join([BRAND_TAG] + non_brand[:4])
        personal_ig = f"@{IG_PERSONAL_HANDLE}" if IG_PERSONAL_HANDLE else ""
        # Reserve "\n\n@handle" + "\n\n<url>" up front so they always fit.
        mention_reserved = (len(personal_ig) + 2) if personal_ig else 0
        url_reserved = (len(WEBSITE_URL) + 2) if WEBSITE_URL else 0
        body = f"{hook}.\n\n{cta_or_sub}\n\n{tag_str}"
        body = _truncate(body, 500 - url_reserved - mention_reserved)
        if WEBSITE_URL and (len(body) + len(WEBSITE_URL) + 2) <= 500:
            body = f"{body}\n\n{WEBSITE_URL}"
        if personal_ig and (len(body) + len(personal_ig) + 2) <= 500:
            body = f"{body}\n\n{personal_ig}"
        # Final hard guard, same logic as X
        if len(body) > 500:
            log.warning(f"Threads caption length {len(body)} > 500 after assembly; emergency truncate")
            body = body[:497].rstrip() + "..."
        return body

    # Generic fallback
    body = f"{title}\n\n{vo}\n\n{' '.join(tags[:5])}"
    body = _truncate(body, 1000)
    return f"{body}{_website_suffix_if_fits(body, 1000)}"


def pick_video_for_platform(render_dir: Path, platform: str) -> Path | None:
    """Pick the best MP4 file in render_dir for the given platform.

    2026-05-15 -- switched IG to prefer 9:16 (final_f5.mp4). The IG UI in
    2026 routes "New post" through the Reel composer which expects 9:16.
    Operator's prior IG tests with linkedin_4x5.mp4 produced silent rejects
    (success_toast matched but tiles_after=0).
    """
    # Priority order:
    #   final_f5.mp4 (F5-TTS voice clone, 9:16)
    #   final.mp4 (legacy current)
    #   linkedin_4x5.mp4 (4:5, only useful for true feed posts)
    for name in ("final_f5.mp4", "final.mp4"):
        p = render_dir / name
        if p.exists() and p.stat().st_size > 100_000:
            return p
    # Fallback to 4:5 if no 9:16 available
    p = render_dir / "linkedin_4x5.mp4"
    if p.exists() and p.stat().st_size > 100_000:
        return p
    return None


def _log_post(entry: dict) -> None:
    POST_LOG.parent.mkdir(parents=True, exist_ok=True)
    with POST_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    # Advance the shipped ledger on a real post (rule #7 lifecycle:
    # generated -> posted). Covers agentic renders (already in the ledger from
    # execute.stage_for_publisher) AND dashboard-staged renders (recorded here
    # from the manifest topic). Best-effort — a ledger error never blocks a post.
    if entry.get("status") in ("posted", "posted_text_only"):
        try:
            from contentops import ledger
            rd = entry.get("render_dir") or ""
            rid = Path(rd).name
            if rid:
                if ledger.get(rid) is None:
                    topic = None
                    mf = Path(rd) / "manifest.json"
                    if mf.exists():
                        try:
                            topic = json.loads(mf.read_text(encoding="utf-8")).get("topic")
                        except Exception:
                            pass
                    if topic:
                        ledger.record_generated(rid, topic)
                ledger.mark_posted(rid, entry.get("platform") or "?", entry.get("url"))
        except Exception as ex:
            log.warning(f"ledger.mark_posted failed: {type(ex).__name__}: {ex}")


# ── FRESHNESS GATE (2026-06-11) ────────────────────────────────────────────
# Regression root cause: stale renders (days/weeks old) sitting in the approval
# queue were swept to LIVE socials by the hourly publisher with NO age check —
# so off-topic, out-of-date videos posted. Operator: "we need the most updated
# one always in the loop." A render is STALE when its produced video (final*.mp4)
# — or, failing that, its manifest staged_at — is older than
# CONTENTOPS_MAX_RENDER_AGE_H (default 36h). Stale renders are REFUSED on every
# platform unless CONTENTOPS_ALLOW_STALE=1. This sits in publish_render() so it
# covers EVERY posting path (manual CLI, nightly sweep, scheduled Post_* slots).
def _render_age_hours(render_dir: Path) -> float:
    """Age in hours of a render's freshest content signal (lower = fresher)."""
    newest: float | None = None
    for name in ("final_f5.mp4", "final.mp4"):
        p = render_dir / name
        if p.exists():
            m = p.stat().st_mtime
            newest = m if newest is None else max(newest, m)
    if newest is None:
        mani = render_dir / "manifest.json"
        if mani.exists():
            try:
                staged = json.loads(mani.read_text(encoding="utf-8")).get("staged_at")
                if staged:
                    newest = datetime.fromisoformat(
                        str(staged).replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
    if newest is None:
        try:
            newest = render_dir.stat().st_mtime
        except OSError:
            return 0.0
    now = datetime.now(timezone.utc).timestamp()
    return max(0.0, (now - newest) / 3600.0)


def _max_render_age_hours() -> float:
    try:
        return float(os.environ.get("CONTENTOPS_MAX_RENDER_AGE_H", "36"))
    except (TypeError, ValueError):
        return 36.0


def _allow_stale() -> bool:
    return os.environ.get("CONTENTOPS_ALLOW_STALE", "").strip().lower() in (
        "1", "true", "yes", "on")


def publish_render(render_dir: Path, platforms: tuple[str, ...],
                   dry_run: bool = False) -> dict[str, Any]:
    """Publish one render's MP4 to each platform."""
    # 2026-05-31: publish_now used to hard-require spec.json (the older schema
    # emitted by the now-deleted growing_diagram_pipeline). Newer renders from
    # make_news_video.py emit news_plan.json instead (topic, headline, hook,
    # beats, recap, cta). Build a synthetic spec from whichever exists so
    # build_caption() works without a parallel schema. Falls back to
    # post_payload.json (minimal metadata) when neither is available.
    spec_path = render_dir / "spec.json"
    if spec_path.exists():
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    else:
        plan_path = render_dir / "news_plan.json"
        payload_path = render_dir / "post_payload.json"
        if plan_path.exists():
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            spec = {
                "title": plan.get("headline") or plan.get("topic"),
                "caption_hook": plan.get("hook"),
                "caption_cta": plan.get("cta"),
                "voiceover_script": " ".join(
                    (b.get("narration") or "")
                    for b in (plan.get("beats") or [])
                ),
                # Preserve the original keys too in case build_caption gains
                # news-format awareness later.
                "_news_plan": plan,
            }
        elif payload_path.exists():
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            spec = {"title": payload.get("headline") or payload.get("topic")}
        else:
            # 2026-06-02 — ULTIMATE FALLBACK: caption.md + manifest.json. The
            # agentic loop's stage_for_publisher copies ONLY caption.md / final.mp4
            # / manifest.json / preview.gif / thumbnail.png into the approval queue
            # — NOT news_plan.json / post_payload.json. So every agentic render was
            # being skipped with "no spec.json". But caption.md is the fully-built,
            # ready-to-post caption (hook + bullets + CTA + source + hashtags), and
            # it's present in EVERY staged dir. Read it verbatim + pull the topic
            # from manifest.json. This makes publish_now pipeline-agnostic.
            cap_path = render_dir / "caption.md"
            mani_path = render_dir / "manifest.json"
            topic = render_dir.name
            if mani_path.exists():
                try:
                    topic = (json.loads(mani_path.read_text(encoding="utf-8")).get("topic")
                             or topic)
                except Exception:
                    pass
            if cap_path.exists():
                prebuilt = cap_path.read_text(encoding="utf-8").strip()
                if prebuilt:
                    spec = {"title": topic, "_prebuilt_caption": prebuilt}
                else:
                    return {"render_id": render_dir.name, "skipped": "caption.md empty"}
            else:
                return {"render_id": render_dir.name,
                        "skipped": "no spec.json / news_plan.json / post_payload.json / caption.md"}

    results: dict[str, Any] = {"render_id": render_dir.name,
                                "topic": spec.get("title"),
                                "platforms": {}}

    # ---- FRESHNESS GATE: refuse stale renders on every platform ----
    if not _allow_stale():
        age_h = _render_age_hours(render_dir)
        max_h = _max_render_age_hours()
        if age_h > max_h:
            reason = (f"STALE: content age {age_h:.1f}h > "
                      f"CONTENTOPS_MAX_RENDER_AGE_H={max_h:.0f}h "
                      f"(set CONTENTOPS_ALLOW_STALE=1 to override)")
            log.warning(f"[{render_dir.name}] REFUSED on all platforms — {reason}")
            for plat in platforms:
                results["platforms"][plat] = {"skipped": reason, "stale": True}
            results["stale"] = True
            return results
    # ---- end freshness gate ----

    # 2026-05-22 — also honor data/SOCIAL_LOCKDOWN.json. nightly_publisher
    # checks this too, but publish_now.py is a separate CLI bypass path —
    # it would otherwise let a manual dispatch hit a locked platform.
    lockdown_path = ROOT / "data" / "SOCIAL_LOCKDOWN.json"
    locked_set: set[str] = set()
    if lockdown_path.exists():
        try:
            ldata = json.loads(lockdown_path.read_text(encoding="utf-8"))
            for p, entry in ldata.items():
                if p.startswith("_"):
                    continue
                if isinstance(entry, dict) and entry.get("locked"):
                    locked_set.add(p)
        except Exception:
            pass

    for plat in platforms:
        if plat in locked_set:
            results["platforms"][plat] = {"skipped": "LOCKED in data/SOCIAL_LOCKDOWN.json"}
            log.warning(f"[{render_dir.name}] -> {plat} SKIP (locked)")
            continue
        if plat in SKIP_PLATFORMS:
            results["platforms"][plat] = {"skipped": "orange-tier approval required"}
            continue
        video = pick_video_for_platform(render_dir, plat)
        if not video:
            results["platforms"][plat] = {"skipped": "no suitable video"}
            continue
        caption = build_caption(spec, plat)
        if dry_run:
            results["platforms"][plat] = {
                "dry_run": True,
                "video": str(video),
                "caption_preview": caption[:200] + ("..." if len(caption) > 200 else ""),
                "caption_chars": len(caption),
            }
            continue
        # 2026-05-26 — BELT-AND-BRACES DEDUP CHECK (two-tier, final layer).
        # Skips ONLY if hard-blocked (real success) or inside an active
        # retry-backoff window. permanently_failed renders also block here,
        # but the operator can override by setting FORCE_REDISPATCH=<render_id>
        # in the env. The reason string is surfaced into results so the
        # dashboard can show "blocked: backoff:next_retry_in_180min".
        try:
            state = _dispatch_state(render_dir.name, plat)
            force = (os.environ.get("FORCE_REDISPATCH") or "").strip().lower()
            # 2026-06-02 — FORCE_REDISPATCH can ONLY punt a render past a retry-
            # BACKOFF window; it can NEVER override a HARD-BLOCK (a real posted /
            # verify_failed / upload_no_publish row). This is the guarantee that
            # nothing already-posted is ever re-fired, even by a careless force.
            forced = (force and force == render_dir.name.strip().lower()
                      and not state["hard_blocked"])
            if state["blocked"] and not forced:
                results["platforms"][plat] = {
                    "skipped": state["reason"],
                    "retry_attempts": state["retry_attempts"],
                    "next_retry_at": (state["next_retry_at"].isoformat()
                                       if state.get("next_retry_at") else None),
                    "last_status": state["last_status"],
                    "hint": ("Real success already logged — never re-fires."
                             if state["hard_blocked"]
                             else "Inside backoff window. Set FORCE_REDISPATCH="
                                  f"{render_dir.name} to override."),
                }
                log.warning(f"[{render_dir.name}] -> {plat} SKIP ({state['reason']})")
                continue
            if forced:
                log.warning(f"[{render_dir.name}] -> {plat} FORCE_REDISPATCH bypass")
        except Exception as ex:
            # Dedup check failures must NOT block legitimate dispatches —
            # log + continue. The scheduler-level check is the primary defense.
            log.warning(f"[{render_dir.name}] -> {plat} dedup-check error (continuing): {type(ex).__name__}: {ex}")

        try:
            from .social import cdp_posters, verify_posts
            log.info(f"[{render_dir.name}] -> {plat}  ({len(caption)} chars, "
                     f"video={video.name})")
            # PRE-baseline (used by IG tile-delta verification)
            baseline = 0
            try:
                baseline = verify_posts.baseline_for(plat)
            except Exception:
                pass
            # 2026-05-21 -- LinkedIn DUAL POST: each LinkedIn dispatch
            # publishes the same render to BOTH the personal feed AND the
            # Your Brand company page. LinkedIn does NOT auto-show personal-feed
            # @-mentions on the mentioned company's page (only sends a
            # "mentioned by" notification), so the only way to surface
            # content on both feeds is to post twice. Both posts share the
            # caption + video; only the entry URL and @-mention target
            # differ.
            #
            # call 1: personal feed (linkedin.com/feed/) → @Your Brand mention
            # call 2: company admin URL                  → @Maintainer mention
            #
            # Disable via LINKEDIN_DUAL_POST=false.
            if plat == "linkedin" and os.environ.get("LINKEDIN_DUAL_POST", "true").lower() != "false":
                # First post: personal feed
                r = cdp_posters.post_linkedin(
                    caption, video=video,
                    company_admin_url=None,  # personal feed
                    mention_query="Your Brand Technologies",
                )
                results["platforms"][plat] = r
                # If first post succeeded, fire the second one to Your Brand page
                if r.get("status") in ("posted", "verify_failed", "unknown"):
                    log.info(f"[{render_dir.name}] -> linkedin DUAL: queuing company-page post in 45s")
                    import time as _t
                    _t.sleep(45)  # gentle gap so LinkedIn doesn't flag spam
                    try:
                        r2 = cdp_posters.post_linkedin(
                            caption, video=video,
                            company_admin_url="https://www.linkedin.com/company/111345636/admin/page-posts/published/",
                            mention_query="ContentOps Maintainer",
                        )
                        results["platforms"]["linkedin_company"] = r2
                        _log_post({
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "render_dir": str(render_dir),
                            "platform": "linkedin_company",
                            "video": str(video),
                            "caption_chars": len(caption),
                            "status": r2.get("status", "unknown"),
                            "url": r2.get("url"),
                            "posted_at": r2.get("posted_at"),
                            "verified": False,  # second post not separately verified
                            "verify_hint": None,
                            "dual_post_of": "linkedin",
                        })
                        log.info(f"[{render_dir.name}] -> linkedin_company status={r2.get('status')}")
                    except Exception as ex:
                        log.warning(f"[{render_dir.name}] -> linkedin_company failed: {type(ex).__name__}: {ex}")
                        results["platforms"]["linkedin_company"] = {"error": f"{type(ex).__name__}: {ex}"}
            elif plat == "linkedin_company":
                # 2026-05-26 — STANDALONE linkedin_company DISPATCH.
                # The publisher's eligibility scorer can pick linkedin_company
                # independently of linkedin (they have separate cap/spacing
                # counters). When linkedin personal is in its 24h spacing
                # cooldown but linkedin_company has been quiet for days, this
                # branch fires the company-page post directly via post_linkedin
                # with the company_admin_url set.
                # Previously: routed to cdp_posters.post('linkedin_company',
                # ...) which crashed (no such poster — linkedin_company was
                # only a dual-post side effect). Operator dispatch 2026-05-26
                # 14:45 surfaced the crash.
                r = cdp_posters.post_linkedin(
                    caption, video=video,
                    company_admin_url="https://www.linkedin.com/company/111345636/admin/page-posts/published/",
                    mention_query="ContentOps Maintainer",  # tag the founder personal
                )
                results["platforms"][plat] = r
            else:
                r = cdp_posters.post(plat, caption, video=video)
                results["platforms"][plat] = r
            # 2026-05-15 -- SELF-HEALING VERIFY per operator request.
            # After every post attempt, check the platform within 90s. If
            # the post is missing or text-only (when video was expected),
            # mark status=verify_failed with a hint for the next session.
            post_status = r.get("status", "unknown")
            # 2026-05-19 -- fragment is a CONTIGUOUS substring of the caption
            # that was just posted. Verifiers (X / LinkedIn / YouTube) do
            # `needle in post_text` substring matching, so the fragment must
            # appear verbatim in the platform output.
            #
            # Strategy: take a 18-30 char slice of the caption, starting
            # after any leading emoji / hashtag / punctuation. Skips the
            # first 3 words if any are <=3 chars (e.g. emoji-only opener).
            # Falls back to title-derived fragment for platforms that
            # don't include any caption text we can substring-match.
            import re as _re
            def _pick_fragment(source_text: str) -> str:
                # Strip leading emoji / non-text noise per line, take the
                # first line with real letters.
                for raw_line in source_text.splitlines():
                    line = raw_line.strip()
                    # Drop leading non-alphanumeric run
                    line = _re.sub(r"^[^A-Za-z0-9]+", "", line)
                    # Drop trailing hashtags / mentions for the snippet
                    line = _re.sub(r"\s+[#@]\S+.*$", "", line)
                    # Need at least 14 alphabetic chars to be useful
                    if sum(1 for ch in line if ch.isalpha()) < 14:
                        continue
                    # Take first 24 chars and round down to the last word
                    # boundary so we don't half-cut a word.
                    snippet = line[:28]
                    if " " in snippet and len(snippet) >= 18:
                        snippet = snippet.rsplit(" ", 1)[0]
                    return snippet.lower()
                return ""
            text_fragment = _pick_fragment(caption)
            if not text_fragment:
                text_fragment = _pick_fragment(spec.get("title") or "")
            if not text_fragment:
                text_fragment = (spec.get("title") or "")[:24].lower()
            log.info(f"[{render_dir.name}] -> {plat} verify fragment: {text_fragment!r}")
            verified, diag = False, {}
            try:
                verified, diag = verify_posts.verify_post(
                    plat, text_fragment, timeout_s=90,
                    video_url=r.get("url") if plat == "youtube" else None,
                    baseline_tile_count=baseline,
                )
            except Exception as ex:
                diag = {"verifier_error": f"{type(ex).__name__}: {ex}"}
            # If poster said "posted" but verifier disagrees, override
            if post_status == "posted" and not verified:
                r["status"] = "verify_failed"
                r["verify_diag"] = diag
                log.warning(f"[{render_dir.name}] -> {plat} POSTED but verify FAILED: "
                            f"{diag.get('hint','')}")
            elif verified:
                r["status"] = "posted"
                r["verify_diag"] = diag
                # For LinkedIn: flag text-only posts as a separate failure mode
                if plat == "linkedin" and diag.get("has_video") is False and video:
                    r["status"] = "posted_text_only"
                    r["hint"] = "Post landed but VIDEO did not attach -- retry with transcode-wait check"
                    log.warning(f"[{render_dir.name}] -> {plat} text-only post (video missing)")
            _log_post({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "render_dir": str(render_dir),
                "platform": plat,
                "video": str(video),
                "caption_chars": len(caption),
                "status": r.get("status", "unknown"),
                "url": r.get("url"),
                "posted_at": r.get("posted_at"),
                "verified": verified,
                "verify_hint": diag.get("hint") if not verified else None,
            })
        except Exception as ex:
            err = f"{type(ex).__name__}: {ex}"
            log.error(f"[{render_dir.name}] -> {plat} FAILED: {err}")
            log.error(traceback.format_exc())
            # 2026-05-28 — TELEMETRY + CHROME-DOWN CLASSIFICATION FIX.
            #
            # Before this fix the exception path wrote a *minimal* post_log
            # entry (no verify_hint, no video, no caption_chars), which made
            # dashboard / audit scripts that read verify_hint show empty
            # strings for every failure. The error WAS captured in the
            # `error` field, but tooling did not look there. Symmetry with
            # the success branch fixes that — `verify_hint` now carries the
            # exception summary so a single field tells you what went wrong.
            #
            # Second: classify ConnectionError to the CDP debug port as
            # status="chrome_down" instead of generic "failed". Almost every
            # 2026-05-25 → 2026-05-27 failure was Chrome not running with
            # --remote-debugging-port=9222 when the cron tick fired. Marking
            # those as chrome_down (and excluding chrome_down from the
            # _COUNTS_AS_ATTEMPTED set in nightly_publisher.py) means a
            # Chrome-down sweep does not burn through the platform's daily
            # cap. Operator sees the run was a no-op rather than a wasted
            # publish slot.
            err_low = err.lower()
            is_chrome_down = (
                "9222" in err and (
                    "connectionerror" in err_low
                    or "connection could be made" in err_low
                    or "max retries exceeded" in err_low
                    or "winerror 10061" in err_low
                )
            )
            status = "chrome_down" if is_chrome_down else "failed"
            if is_chrome_down:
                log.warning(f"[{render_dir.name}] -> {plat} classified chrome_down — "
                            f"Chrome on :9222 unreachable. Skipping cap-slot consumption.")
                results["platforms"][plat] = {"error": err, "status": "chrome_down"}
            else:
                results["platforms"][plat] = {"error": err}
            _log_post({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "render_dir": str(render_dir),
                "platform": plat,
                "video": str(video) if 'video' in locals() and video else None,
                "caption_chars": len(caption) if 'caption' in locals() else 0,
                "status": status,
                "error": err,
                "verify_hint": err[:400],
            })
    return results


def _set_manifest_approved(render_id: str, approved: bool = True) -> bool:
    """Mark a staged render approved/unapproved (rule #8 gate). Returns False if
    the render dir/manifest doesn't exist. nightly_publisher posts ONLY renders
    whose manifest is approved."""
    mf = QUEUE_DIR / render_id / "manifest.json"
    if not mf.exists():
        return False
    try:
        m = json.loads(mf.read_text(encoding="utf-8"))
    except Exception:
        m = {}
    m["approved"] = bool(approved)
    m["status"] = "approved" if approved else "pending_approval"
    m["approved_at"] = datetime.now(timezone.utc).isoformat() if approved else None
    mf.write_text(json.dumps(m, indent=2, default=str), encoding="utf-8")
    return True


def main() -> int:
    # Windows console is cp1252 by default; captions routinely contain emoji
    # (🚀🔥) so print(json.dumps(...)) crashed with UnicodeEncodeError AFTER the
    # plan was built. Same UTF-8 reconfigure the make_* scripts + motion_diagram_daily use.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="publish_now")
    ap.add_argument("--platforms", default=",".join(DEFAULT_PLATFORMS),
                    help=f"comma list. default: {','.join(DEFAULT_PLATFORMS)}")
    ap.add_argument("--render-id", default=None,
                    help="publish only this specific render (by dir name)")
    ap.add_argument("--dry-run", action="store_true",
                    help="build captions + pick videos; do not post")
    ap.add_argument("--approve", metavar="RENDER_ID", default=None,
                    help="mark this render approved (rule #8 gate) and EXIT — does not post")
    ap.add_argument("--unapprove", metavar="RENDER_ID", default=None,
                    help="revoke approval for this render and EXIT")
    args = ap.parse_args()

    # Approval is a standalone action: set the flag, don't post.
    if args.approve or args.unapprove:
        rid = args.approve or args.unapprove
        ok = _set_manifest_approved(rid, approved=bool(args.approve))
        verb = "approved" if args.approve else "unapproved"
        print(f"{verb}: {rid}" if ok else f"render not found in queue: {rid}")
        return 0 if ok else 1

    if KILL_SWITCH.exists():
        print(f"HALT: kill switch present at {KILL_SWITCH}")
        return 2

    # 2026-05-25 — TIME-BASED PAUSE SWITCH (shared with nightly_publisher).
    # If operator wrote data/CONTENTOPS_PAUSED.json (meeting, focus work),
    # bail out cleanly even on manual CLI dispatch.
    try:
        import sys as _sys
        _sys.path.insert(0, str(ROOT))
        # 2026-05-27 — UNIFIED STATE CHECK. Honors both new
        # CONTENTOPS_STATE.json and legacy CONTENTOPS_PAUSED.json.
        from contentops.app_state import should_run
        ok, reason = should_run()
        if not ok:
            print(f"NOT RUNNING — exiting. reason={reason}")
            return 0
    except Exception:
        pass

    # 2026-05-25 — SHARED LOCK with nightly_publisher to prevent dispatch race
    # (manual CLI + cron both firing the same render in parallel = duplicate
    # platform posts before either has written to post_log.jsonl). Stale lock
    # > 30min is ignored. Matches scripts/nightly_publisher.py:316 logic.
    import time as _time
    LOCK = ROOT / "data" / "scheduler.lock"
    if LOCK.exists():
        age = _time.time() - LOCK.stat().st_mtime
        if age < 1800:
            print(f"another dispatch in progress (lock age {int(age)}s) — exiting cleanly")
            return 0
        print(f"stale lock (age {int(age)}s) — ignoring")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(f"pid={os.getpid()} src=publish_now started={datetime.now(timezone.utc).isoformat()}",
                    encoding="utf-8")

    try:
        # 2026-06-03 — ensure the bot's DEDICATED Chrome is healthy before posting.
        # Restarts ONLY the dedicated Chrome (never the operator's everyday Chrome) if
        # it's wedged or tab-bloated — the root cause of the cross-platform post
        # failures (accumulated tabs -> CDP timeouts -> chrome_down/selector-timeout).
        # No-op when already healthy or not in dedicated mode.
        try:
            from contentops.social.session import ensure_healthy_dedicated_chrome
            ensure_healthy_dedicated_chrome()
        except Exception as _hx:
            log.warning(f"dedicated chrome health check skipped: {type(_hx).__name__}: {_hx}")

        platforms = tuple(p.strip() for p in args.platforms.split(",") if p.strip())

        targets = []
        if args.render_id:
            d = QUEUE_DIR / args.render_id
            if d.is_dir():
                targets.append(d)
        else:
            targets = [d for d in sorted(QUEUE_DIR.iterdir()) if d.is_dir()]

        print(f"=== publish_now | platforms={platforms} | targets={len(targets)} | dry={args.dry_run} ===")
        all_results = []
        for t in targets:
            r = publish_render(t, platforms, dry_run=args.dry_run)
            all_results.append(r)
            print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0
    finally:
        # 2026-06-03 — DO NOT prune tabs here. Operator caught the real bug: a video
        # keeps uploading to the platform AFTER the composer closes; closing the tab
        # right after Post CANCELS the in-flight upload and the post never lands. Tab
        # accumulation is handled at batch START (ensure_healthy_dedicated_chrome prunes
        # a clean slate next round), which is safe because last round's uploads are long
        # done by then. Pruning at the END would abort a still-uploading post.
        try:
            LOCK.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
