"""Viral signal engine — Layer 2 of the blueprint.

Scores unscored items (0-100). Small local models are unreliable at single-shot
composite scoring, so we decompose the signal into LLM rubric checks combined
with DETERMINISTIC heuristics that the flaky model cannot drag down:

  * hook_strength    (LLM,       0-40): emotional pull / curiosity gap / novelty
  * niche_relevance  (LLM,       0-30): how central to the niche — with a
                                        deterministic keyword FLOOR so the model
                                        returning rel=0 for an obviously on-topic
                                        headline can't tank the score.
  * source_authority (heuristic, 0-12): well-known outlets score higher
  * engagement_hint  (heuristic, 0-8) : HN score/comments, Reddit upvotes
  * recency          (heuristic, 0-12): FRESHNESS — newest news ranks highest.
                                        Best-in-class news ranking (HN, Google
                                        News, Reddit-hot) all center on time
                                        decay; this is the component that makes
                                        "use the most updated news" real.
  * magnitude        (heuristic, 0-8) : objectively-big events — model launches,
                                        funding rounds, breaches, zero-days.

Total is capped at 100. The two deterministic additions (recency + magnitude)
exist because the operator saw top stories (e.g. a brand-new Claude model)
rate ~60 and fall under the post threshold: a fresh, high-magnitude story from
an authoritative source now clears 70 even when the local LLM is stingy.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from . import db
from .llm import chat_json_fast as chat_json

SIGNAL_SYSTEM = (
    "You rate how likely a tech headline is to drive engagement as short-form video content. "
    "Apply the rubric strictly. Never invent facts not in the headline."
)

SIGNAL_USER_TEMPLATE = """Niche: {niche}
Niche keywords: {keywords}

Headline: {title}
Source: {source}
Summary (may be empty or noisy): {summary}

Rate two signals as integers. Respond as JSON:
{{
  "hook_strength": <0-40>,        # title curiosity gap, surprise, concrete stakes
  "niche_relevance": <0-30>,      # 30 = directly about the niche; 10 = tangential; 0 = off-topic
  "reason": "<20 words max>"
}}"""

# Source authority (0-15 internal, contributes up to 12 after the cap). Keys must
# match the `source` string the scrapers store: RSS uses the niches.yaml `name`,
# HN uses "hn", Reddit uses "reddit:<sub>", GH uses "gh_trending:<lang>".
AUTHORITATIVE_SOURCES = {
    # aggregators / community
    "hn": 12,
    # AI press
    "TechCrunch AI": 13,
    "VentureBeat AI": 11,
    "The Verge AI": 13,
    "Ars Technica AI": 13,
    "Wired AI": 13,
    "MIT Technology Review AI": 14,
    "Semafor Technology": 11,
    # AI labs / first-party (a launch announced here IS the news)
    "Anthropic Blog": 15,
    "OpenAI Blog": 15,
    "Google DeepMind Blog": 15,
    "HuggingFace Blog": 12,
    "Meta AI Blog": 13,
    "Anthropic Engineering": 13,
    "OpenAI Research": 14,
    # security press
    "Krebs on Security": 15,
    "Bleeping Computer": 12,
    "The Hacker News": 12,
    "Dark Reading": 12,
    "SecurityWeek": 11,
    "TechRadar Pro Security": 9,
    "The Record (Recorded Future)": 12,
    "CISA Cybersecurity Advisories": 14,
    # education / practitioner blogs
    "Latent Space (Swyx)": 12,
    "Phil Schmid": 11,
    "Jay Alammar (visualizing ML)": 12,
    "Eugene Yan (applied ML)": 11,
    "Simon Willison": 12,
    "Sebastian Raschka (Magazine)": 12,
    "Chip Huyen": 11,
    "LangChain Blog": 10,
    # tech-breaking wires
    "Reuters Technology": 14,
    "CNBC Technology": 12,
    "BBC Technology": 13,
    "Axios Technology": 12,
    "Platformer (Casey Newton)": 12,
}

SRC_CAP = 12
ENG_CAP = 8
RECENCY_CAP = 12
MAGNITUDE_CAP = 8

# Deterministic magnitude cues — a story hitting these is objectively big news
# regardless of how the local model felt about the hook. Grouped so one story
# can't run up the score by repeating synonyms within a single category.
_MAGNITUDE_GROUPS: list[list[str]] = [
    # product launches / releases
    ["launch", "launches", "launched", "unveil", "unveils", "announces", "announced",
     "introducing", "introduces", "released", "release of", "rolls out", "debuts",
     "now available", "general availability", "ships", "open-sources", "open sources"],
    # new model / frontier signal
    ["new model", "frontier model", "next-gen", "next generation", "flagship model",
     "gpt-", "claude ", "gemini ", "llama ", "grok ", "mistral ", "o3", "o4"],
    # business / money
    ["raises $", "raises ", "billion", "funding round", "acquires", "acquisition",
     "ipo", "valuation", "valued at", "merger"],
    # security severity
    ["zero-day", "zero day", "actively exploited", "critical vulnerability", "rce",
     "cve-", "data breach", "ransomware", "supply chain attack", "data leak", "exposed"],
    # high-impact events
    ["banned", "bans", "lawsuit", "sues", "sued", "outage", "shuts down", "shutdown",
     "recall", "antitrust", "resigns", "lays off", "layoffs", "leaked", "leak"],
]


def _source_score(source: str) -> int:
    if source in AUTHORITATIVE_SOURCES:
        return min(SRC_CAP, AUTHORITATIVE_SOURCES[source])
    if source.startswith("reddit:"):
        return 8
    if source.startswith("gh_trending:"):
        return 10
    return 6


def _engagement_hint(summary: str | None) -> int:
    """0-8. Rescaled down from the old 0-15 so raw HN comment counts no longer
    out-muscle genuine breaking news. A fresh RSS item with no upvote data gets a
    neutral baseline (3) instead of a penalty — its freshness is rewarded by the
    recency component, not punished here."""
    if not summary:
        return 3
    try:
        parts = dict(p.split("=") for p in summary.split() if "=" in p)
        score = int(parts.get("score", 0))
        comments = int(parts.get("comments", 0))
        if score >= 300 or comments >= 150:
            return 8
        if score >= 100 or comments >= 50:
            return 6
        if score >= 30 or comments >= 15:
            return 5
    except (ValueError, AttributeError):
        pass
    return 3


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    # ISO 8601 (our scraped_at, most blogs): tolerate a trailing Z.
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        pass
    # RFC 2822 (classic RSS <pubDate>: "Wed, 11 Jun 2026 14:03:00 GMT").
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        pass
    return None


def _recency_score(item: dict[str, Any]) -> int:
    """0-12 by how fresh the item is. Prefer the publisher's own timestamp;
    fall back to when we scraped it. Unknown date → neutral-low (treat as a day
    old) so a missing pubDate neither rockets nor buries the item."""
    dt = _parse_dt(item.get("published_at")) or _parse_dt(item.get("scraped_at"))
    if dt is None:
        return 6
    age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    if age_h < 0:
        age_h = 0.0  # future timestamp / clock skew — treat as brand new
    for limit, pts in ((3, 12), (6, 11), (12, 10), (24, 8), (48, 5), (72, 3), (168, 1)):
        if age_h <= limit:
            return pts
    return 0


def _magnitude_score(title: str, summary: str | None) -> int:
    """0-8. Count how many distinct categories of 'big event' the headline hits.
    Deterministic — independent of the flaky LLM — so a real launch/breach/funding
    story gets credit even when the model under-rates the hook."""
    text = f"{title} {summary or ''}".lower()
    hits = sum(1 for group in _MAGNITUDE_GROUPS if any(cue in text for cue in group))
    return min(MAGNITUDE_CAP, hits * 3)


def _keyword_relevance(title: str, summary: str | None, keywords: list[str]) -> int:
    """Deterministic floor for niche relevance (0-30). Defends against the
    observed pathology where the local model returns niche_relevance=0 for a
    headline that plainly contains the niche's own keywords."""
    text = f"{title} {summary or ''}".lower()
    hits = sum(1 for k in keywords if k and k.strip().lower() in text)
    if hits == 0:
        return 0
    return min(30, 12 + 6 * (hits - 1))  # 1 hit→12, 2→18, 3→24, 4+→30


def score_item(niche: str, keywords: list[str], item: dict[str, Any]) -> tuple[float, str]:
    user = SIGNAL_USER_TEMPLATE.format(
        niche=niche,
        keywords=", ".join(keywords),
        title=item["title"],
        source=item["source"],
        summary=(item.get("summary") or "")[:400],
    )
    # Gemma/Qwen need a generous max_tokens ceiling even for short responses
    # or the chat template hits an early-stop and returns empty string.
    try:
        r = chat_json(SIGNAL_SYSTEM, user, max_tokens=600)
        hook = max(0, min(40, int(r.get("hook_strength", 0))))
        rel_llm = max(0, min(30, int(r.get("niche_relevance", 0))))
        reason = (r.get("reason") or "")[:160]
    except Exception as e:
        hook, rel_llm, reason = 0, 0, f"llm-error: {type(e).__name__}"

    # Relevance: trust the model when it's confident, but never below the
    # deterministic keyword floor — this is what stops rel=0 on obvious matches.
    rel_floor = _keyword_relevance(item["title"], item.get("summary"), keywords)
    rel = max(rel_llm, rel_floor)

    src = _source_score(item["source"])
    eng = _engagement_hint(item.get("summary"))
    rec = _recency_score(item)
    mag = _magnitude_score(item["title"], item.get("summary"))

    total = min(100.0, float(hook + rel + src + eng + rec + mag))
    full_reason = (
        f"hook={hook} rel={rel} src={src} eng={eng} rec={rec} mag={mag} | {reason}"
    )
    return total, full_reason


def score_niche(niche: str, limit: int = 30, rescore: bool = False) -> int:
    """Score unscored items for a niche (newest first). Returns count scored.
    With rescore=True, also re-applies the current rubric to already-scored rows
    (recovers items frozen under an older rubric — e.g. before recency/magnitude)."""
    from .scraper import load_niches

    cfg = load_niches().get(niche, {})
    keywords = cfg.get("keywords", [])

    items = db.rescorable(niche=niche, limit=limit) if rescore else db.unscored(niche=niche, limit=limit)
    for it in items:
        score, reason = score_item(niche, keywords, dict(it))
        db.save_score(it["id"], score, reason)
    return len(items)
