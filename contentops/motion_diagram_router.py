"""Motion Diagram lane router -- classify scraped items as news/education/security.

Input: a viral_queue item dict (title, summary, source, score, ...).
Output: (lane, lane_confidence) tuple. Lane is one of "news", "education",
"security". Default is "news" when no lane keyword matches strongly.

Why keyword matching, not LLM:
  This runs over EVERY viral-queue item every day. LLM classification at
  that volume burns subscription quota. Keyword routing is deterministic,
  cheap, and the lane assignment only needs to be ~80% accurate.

Operator can tune SECURITY_KEYWORDS / EDUCATION_KEYWORDS lists by editing
this file. The default lists are seeded for the AI/dev-tools niche where
ContentOps currently scrapes.

2026-05-30 cleanup: VALID_LANES moved here from motion_diagram_planner (deleted
along with the rest of the gold_explainer cluster). The post-cleanup pipeline
only renders three of these in production — news, education, security — via
make_news_video / make_diagram_video. The other VALID_LANES entries are kept
for historical compatibility with scored items still tagged with them in
viral_queue/, but motion_diagram_daily collapses anything not "news" into the
diagram lane.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

# Lane vocabulary — the full set the scraper/scorer may tag items with. The
# cron driver (motion_diagram_daily) splits this into {news} → news_recap
# pipeline and {everything else} → diagram_explainer pipeline.
VALID_LANES = ("news", "education", "security", "system_design", "terminal_compare",
               "viral_list", "stat_shock", "myth_vs_reality")

log = logging.getLogger("contentops.motion_diagram_router")

# Suitability heuristic -- which topics fit the motion-diagram format.
# A motion diagram needs a WORKFLOW (steps/stages/components), a COMPARISON
# (X vs Y), or a THREAT PATH (attack -> impact -> defense). Pure event news
# ("X acquired Y", "stock dropped 5%", "exec hired") has no workflow to draw
# and the planner produces stilted output. We score topics 0-100 and require
# >=40 to qualify.
#
# Positive signals (workflow-suitable): give big boosts
WORKFLOW_KEYWORDS: tuple[str, ...] = (
    " vs ", " versus ", "explained", "how to", "how it works", "how does",
    "architecture", "framework", "pipeline", "workflow", "stack", "system",
    "tutorial", "deep dive", "anatomy of", "step by step", "walkthrough",
    "demystified", "primer", "introduction to", "fundamentals", "guide to",
    "ultimate guide", "complete guide",
    # Component-language: implies a multi-part structure
    "stages", "steps", "layers", "components", "parts", "phases", "tiers",
    "modules", "blocks", "pillars",
    # AI/tech-specific multi-part topics
    "agent architecture", "agentic", "agent workflow", "memory tier",
    "rag pipeline", "prompt chain", "tool chain", "model orchestration",
)

# Negative signals (event news, NOT diagrammable). Subtract from score.
NON_DIAGRAM_KEYWORDS: tuple[str, ...] = (
    "raises", "raised", "valuation", "funding round", "series a", "series b",
    "series c", "ipo", "earnings", "revenue", "quarterly",
    "acquires", "acquired", "acquires for", "merger",
    "hires", "hired", "joins", "departs", "fired", "resigned", "promoted",
    "launched", "announces", "rolls out", "released",
    "drops", "sinks", "soars", "plunges", "surges", "rallies",
    "stock", "shares", "market cap",
    "lawsuit", "sued", "court", "settlement",
    "removed from", "deprecated", "sunset", "discontinued", "shut down",
    "ban", "banned", "blocked", "restricts",
)

# Threat-path-friendly (security lane motion-diagram).
# Note: dropped lone "rce " -- false-positive inside "workforce". Long-form
# "remote code execution" covers the same concept without ambiguity.
THREAT_KEYWORDS: tuple[str, ...] = (
    "attack path", "kill chain", "exploit chain", "attack vector",
    "prompt injection", "jailbreak", "privilege escalation",
    "supply chain attack", "remote code execution",
    "vulnerability chain", "zero-day chain", "lateral movement",
    "defense in depth", "threat model", "attack surface",
)


SECURITY_KEYWORDS: tuple[str, ...] = (
    # Generic security
    "vulnerability", "cve-", "exploit", "0day", "zero-day", "0-day",
    "breach", "leaked", "hacked", "pwn", "compromise", "backdoor",
    "phishing", "ransomware", "malware", "supply-chain", "supply chain",
    "auth bypass", "authentication bypass", "rce", "remote code execution",
    "xss", "sqli", "csrf", "ssrf", "deserialization",
    # AI-security specific (the lane SisterProject lives in)
    "prompt injection", "jailbreak", "model poisoning", "data exfil",
    "agent abuse", "tool abuse", "indirect prompt", "training data leak",
    "membership inference", "model inversion", "adversarial",
    "ai security", "ai safety", "alignment failure", "rogue agent",
    "permission bypass", "sandbox escape", "guardrail bypass",
)

EDUCATION_KEYWORDS: tuple[str, ...] = (
    # Explainer signals
    " vs ", " versus ", "explained", "how to", "how it works",
    "tutorial", "beginner", "fundamentals", "introduction to",
    "what is", "what are", "primer", "cheatsheet", "cheat sheet",
    "deep dive", "from scratch", "ultimate guide", "complete guide",
    "step by step", "walkthrough", "demystified", "in 5 minutes",
    "in 10 minutes", "anatomy of",
    # AI-education specific
    "rag vs", "vs rag", "fine-tuning", "fine tuning", "prompt engineering",
    "embedding", "tokenization", "attention mechanism", "transformer",
    "mixture of experts", "chain of thought", "tool use", "agentic",
    # 2026-06-06 (operator: "preorder traversal in binary tree" was mis-filed as
    # NEWS and rendered with unrelated stock b-roll). The keyword set was all
    # AI/dev-tools vocab — CS-fundamentals/DSA explainers matched nothing and fell
    # through to the news default. These route DSA/CS concept topics to the diagram
    # pipeline (where the tree/structure is actually DRAWN, not stock-broll'd).
    "binary tree", "binary search", "tree traversal", "traversal",
    "preorder", "inorder", "postorder", "level order", "depth first", "breadth first",
    "data structure", "data structures", "algorithm", "algorithms",
    "linked list", "hash table", "hash map", "stack and queue", "priority queue",
    "time complexity", "space complexity", "big o", "big-o", "asymptotic",
    "recursion", "dynamic programming", "memoization", "backtracking",
    "sorting algorithm", "merge sort", "quick sort", "binary heap",
    "graph traversal", "dijkstra", "two pointer", "sliding window", "trie",
)

NEWS_KEYWORDS_REINFORCE: tuple[str, ...] = (
    # Strong NEWS signals -- these REINFORCE news classification even if a
    # weak education/security match exists. Catches "Anthropic launched X
    # which improves security" style posts.
    "raises", "raised", "launches", "launched", "announces", "announced",
    "ships", "shipped", "releases", "released", "rolls out", "rolled out",
    "acquires", "acquired", "valuation", "funding", "series a", "series b",
    "series c", "ipo", "earnings", "revenue",
)

# 2026-05-25 — kodekloud-inspired lane. Topics that fit the V1: NAIVE -> V2:
# CACHE -> V3: ASYNC progression. Architecture / scaling / build-vs-buy.
SYSTEM_DESIGN_KEYWORDS: tuple[str, ...] = (
    "system design", "system-design", "scale to", "scaling story",
    "scale up", "scale down", "from monolith", "monolith to micro",
    "10k users", "1m users", "10m users", "100m users", "billion users",
    "naive solution", "naive approach", "naive baseline",
    "build vs buy", "build or buy", "diy vs", "make vs buy",
    "image upload pipeline", "url shortener", "rate limiter", "load balancer",
    "distributed cache", "message queue", "consistent hashing",
    "leader election", "consensus algorithm", "cap theorem",
    "design a system", "designing a system", "design pattern",
    "high availability", "fault tolerance", "horizontal scaling",
)

# 2026-05-25 — __howitworks_-inspired lane. Topics that fit the dense
# 3-way comparison table format. Anything "X vs Y vs Z" is a primary signal.
TERMINAL_COMPARE_KEYWORDS: tuple[str, ...] = (
    "vs ", " vs", " versus ",
    "rest vs", "vs rest", "graphql vs", "vs graphql", "grpc vs", "vs grpc",
    "sql vs nosql", "tcp vs udp", "http vs https",
    "redis vs", "kafka vs", "rabbitmq vs",
    "pick the right", "when to use", "trade-offs", "tradeoffs",
    "comparison of", "three approaches", "3 approaches", "3 ways",
)

# 2026-05-26 — VIRAL FACELESS-EDU lanes.
# Reverse-engineered from @bytebytego, @theaiengineer, @growthmindsetbusinesss,
# @ai_curious, @futurepedia, @dailydoseofdata_science. The keyword sets here
# are intentionally distinctive — generic "5 X" wouldn't trigger viral_list,
# only "5 best", "top 5", "top 7" etc. that imply a countdown structure.

VIRAL_LIST_KEYWORDS: tuple[str, ...] = (
    "top 5", "top 7", "top 10", "top five", "top seven", "top ten",
    "5 best", "7 best", "10 best", "5 tools", "7 tools", "10 tools",
    "5 ways", "7 ways", "10 ways", "5 skills", "5 frameworks",
    "5 things every", "5 mistakes", "best 5", "5 ai tools",
    "ranked from", "ranking the", "tier list", "do this not that",
)

STAT_SHOCK_KEYWORDS: tuple[str, ...] = (
    "% of", "percent of", "1 in ", "one in ", "out of every",
    "according to a", "study finds", "survey shows", "data reveals",
    "by the numbers", "shocking stat", "stat alone",
    "more than 80%", "more than 90%", "more than 70%",
    "doubled", "tripled", "10x growth", "100x growth", "1000x",
)

MYTH_VS_REALITY_KEYWORDS: tuple[str, ...] = (
    "myth vs", "myths about", "biggest myth", "common misconception",
    "people think", "everyone thinks", "what beginners think",
    "what actually happens", "the truth about", "what no one tells",
    "marketing claim", "industry lie", "buzzword", "debunked",
    "debunking", "fact vs fiction", "perception vs reality",
)

LANE_CONFIDENCE_THRESHOLD = 1


def _normalize(text: str) -> str:
    return " " + text.lower() + " "


def _count_matches(blob: str, keywords: tuple[str, ...]) -> int:
    """Count keyword matches with word boundaries.

    Multi-word phrases use substring match (already boundary-friendly because
    they include leading/trailing context). Single-word keywords use \\b
    word-boundary regex to prevent "rce " matching inside "workforce ".
    """
    count = 0
    for kw in keywords:
        stripped = kw.strip()
        if not stripped:
            continue
        if " " in stripped:
            # Phrase -- substring match is safe
            if kw in blob:
                count += 1
        else:
            # Single token -- require word boundaries
            pattern = r"\b" + re.escape(stripped) + r"\b"
            if re.search(pattern, blob):
                count += 1
    return count


# 2026-06-11 — EXPLAINER-HEAD detection. The count-based education>news rule
# mis-files true explainers as news when the title carries ONE incidental news
# verb (operator: "a concept more related to educational got put as news").
# A title in tutorial GRAMMAR ("how X works", "what is X", "a guide to X",
# "X explained / tutorial / from scratch") is an explainer regardless of an
# incidental launch verb. We detect that grammar explicitly and route to
# education BEFORE the count-tie can leak it into news. Guard in classify_lane:
# 2+ strong news verbs = genuine launch story (keep news) — a real explainer
# almost never stacks launch verbs, so it is unaffected. Title-only by design:
# explainer grammar lives in the headline, not the summary body.
_EXPLAINER_PATTERNS: tuple[str, ...] = (
    r"^\s*how\b.*\bwork(s|ing)?\b",                     # How X works / is working
    r"^\s*how\s+to\b",
    r"^\s*how\s+do(es)?\b",
    r"^\s*what\s+(is|are|the)\b",
    r"^\s*why\s+(is|are|do|does|your)\b",
    r"^\s*when\s+to\s+use\b",
    r"^\s*(a|an|the)?\s*(complete|ultimate|beginner'?s?|practical|visual|gentle)\s+guide\b",
    r"^\s*(intro|introduction)\s+to\b",
    r"^\s*understanding\b",
    r"^\s*(a|an)\s+(deep\s+dive|primer)\b",
    r"^\s*demystif",                                    # demystified / demystifying
    r"^\s*anatomy\s+of\b",
    r"\bexplained\b\s*$",                               # "... explained" tail
    r"\bfrom\s+scratch\b",
    r"\bstep[\s-]by[\s-]step\b",
    r"\bfor\s+beginners\b",
    r"\b(tutorial|walkthrough|cheat\s*sheet)\b",
    r"\bdeep\s+dive\s+into\b",
)


def _explainer_title(title: str) -> bool:
    """True when the TITLE is written in explainer/tutorial grammar."""
    t = title.lower().strip()
    return any(re.search(p, t) for p in _EXPLAINER_PATTERNS)


def classify_lane(item: dict[str, Any]) -> tuple[str, dict[str, int]]:
    """Return (lane, scores) where scores is the per-lane match count.

    Decision rule (2026-05-25 — extended for system_design + terminal_compare):
      0. If item.lane_hint is set (from inspiration_sources.yaml), honor it
         straight away — the source curator already classified it.
      1. Tally hits across title+summary for every lane.
      2. If terminal_compare >= 2 (strong "X vs Y vs Z" pattern): pick it.
         (>=2 because "vs" is also in education's general keywords; we need
         a STRONG terminal-compare signal to claim that specialized lane.)
      3. If system_design >= 1: pick it.
      4. If security >= threshold AND security >= education: pick security.
      5. If education >= threshold AND education > news_reinforce: pick education.
      6. Else: news (default).

    Order matters — terminal_compare and system_design get FIRST refusal so
    that "REST vs GraphQL" doesn't get scooped by education (which also
    matches " vs ") and "10M users scale" doesn't get scooped by news.
    """
    # Honor explicit lane_hint from the inspiration scraper (it knows the
    # source account's specialty better than keyword matching can guess).
    hint = (item.get("lane_hint") or "").strip().lower()
    if hint in VALID_LANES:
        return hint, {"lane_hint": 1}

    title = str(item.get("title") or "")
    summary = str(item.get("summary") or "")
    blob = _normalize(title + " " + summary)

    scores = {
        "security": _count_matches(blob, SECURITY_KEYWORDS),
        "education": _count_matches(blob, EDUCATION_KEYWORDS),
        "system_design": _count_matches(blob, SYSTEM_DESIGN_KEYWORDS),
        "terminal_compare": _count_matches(blob, TERMINAL_COMPARE_KEYWORDS),
        "viral_list": _count_matches(blob, VIRAL_LIST_KEYWORDS),
        "stat_shock": _count_matches(blob, STAT_SHOCK_KEYWORDS),
        "myth_vs_reality": _count_matches(blob, MYTH_VS_REALITY_KEYWORDS),
        "news_reinforce": _count_matches(blob, NEWS_KEYWORDS_REINFORCE),
    }

    # Viral lanes get FIRST refusal (highest engagement on IG/Threads).
    # Each requires a strong-signal threshold to prevent false positives.
    if scores["myth_vs_reality"] >= 1:
        return "myth_vs_reality", scores
    if scores["viral_list"] >= 1:
        return "viral_list", scores
    if scores["stat_shock"] >= 1:
        return "stat_shock", scores
    # terminal_compare needs a STRONG signal (>=2) because " vs " matches
    # both this lane AND education's general comparison keyword.
    if scores["terminal_compare"] >= 2:
        return "terminal_compare", scores
    if scores["system_design"] >= 1:
        return "system_design", scores
    if scores["security"] >= LANE_CONFIDENCE_THRESHOLD and scores["security"] >= scores["education"]:
        return "security", scores
    # 2026-06-11 — explainer-grammar override (see _EXPLAINER_PATTERNS). A title
    # written as a tutorial is education even if it carries ONE incidental news
    # verb; 2+ news verbs = genuine launch story, so keep news (protects the
    # operator's "new Claude model launch = news" intent).
    if _explainer_title(title) and scores["news_reinforce"] < 2:
        scores["explainer_head"] = 1
        return "education", scores
    if (scores["education"] >= LANE_CONFIDENCE_THRESHOLD
            and scores["education"] > scores["news_reinforce"]):
        return "education", scores
    return "news", scores


# --- NEWS-lane recency ranking -------------------------------------------------
# The news lane must surface the FRESHEST story ("as updated as possible"), so it
# is sorted by AGE ASCENDING (newest first); viral score only breaks ties among
# same-age items, and an item with no parseable timestamp sinks below any item we
# can date. (A half-life decay was tried first but underflowed to 0 on an all-stale
# pool, losing all resolution — pure age-asc never does.) Every other lane
# (education / "infographic", security) keeps RAW score = best & hottest concept,
# because a concept explainer is evergreen and recency is irrelevant there.
# Source publish time first (true content age), then our own discovery time.
_RECENCY_FIELDS = ("published_at", "posted_at", "queued_at", "scraped_at",
                   "created_at", "first_seen", "discovered_at", "date")


def _parse_ts(val: Any) -> datetime | None:
    """Best-effort parse of a timestamp into a tz-aware UTC datetime (or None)."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _item_age_hours(item: dict[str, Any], *, now: datetime) -> float | None:
    """Age in hours from the best-available timestamp; None if nothing parses."""
    for field in _RECENCY_FIELDS:
        dt = _parse_ts(item.get(field))
        if dt is None:
            continue
        age = (now - dt).total_seconds() / 3600.0
        if age < -24.0 or dt.year < 2000:   # reject far-future / pre-2000 junk
            continue
        return max(0.0, age)
    return None


def rank_candidates(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group viral-queue items into lane buckets.

    news      -> freshest-first (age ascending; viral score breaks ties)
    education / security / other -> raw viral score desc (best & hottest concept)

    Returns:
      {
        "news":      [item, item, ...],  (freshest first)
        "education": [...],
        "security":  [...],
      }
    Items keep their original keys plus:
      _lane: assigned lane
      _lane_scores: keyword counts dict
    """
    buckets: dict[str, list[dict[str, Any]]] = {l: [] for l in VALID_LANES}
    for it in items:
        lane, scores = classify_lane(it)
        item_copy = dict(it)
        item_copy["_lane"] = lane
        item_copy["_lane_scores"] = scores
        buckets[lane].append(item_copy)

    now = datetime.now(timezone.utc)
    for lane in buckets:
        if lane == "news":
            # Freshest first (age ascending). Annotate each item with its age so the
            # dashboard/plan can audit the order; unknown age -> +inf (sinks below
            # anything we can date). Raw viral score breaks ties among same-age items.
            for it in buckets[lane]:
                age = _item_age_hours(it, now=now)
                it["_age_hours"] = round(age, 2) if age is not None else None
            buckets[lane].sort(key=lambda x: (
                x["_age_hours"] if x.get("_age_hours") is not None else float("inf"),
                -float(x.get("score") or 0.0),
            ))
        else:
            # Best & hottest concept first = raw viral score (recency-independent).
            buckets[lane].sort(key=lambda x: float(x.get("score") or 0), reverse=True)
    return buckets


def score_suitability(item: dict[str, Any]) -> tuple[int, dict[str, int]]:
    """Score 0-100 how well a topic fits the motion-diagram format.

    >= 40: render-worthy (has a workflow / comparison / threat path)
    < 40: skip -- no diagrammable structure, planner will produce stilted output

    Returns (score, breakdown) so the operator/dashboard can audit why an item
    qualified or got skipped.

    Heuristic:
      + base 30 (every item gets a baseline -- doesn't auto-fail)
      + 25 per workflow keyword match (cap at +50)
      + 30 per threat keyword (cap at +60) -- threat-path is the strongest signal
      + 15 for "X vs Y" or " versus " literal (comparison-suitable)
      - 25 per non-diagram keyword match (event/news-only)
    """
    title = str(item.get("title") or "")
    summary = str(item.get("summary") or "")
    blob = _normalize(title + " " + summary)

    wf_hits     = _count_matches(blob, WORKFLOW_KEYWORDS)
    nondia_hits = _count_matches(blob, NON_DIAGRAM_KEYWORDS)
    threat_hits = _count_matches(blob, THREAT_KEYWORDS)
    has_versus  = (" vs " in blob) or (" versus " in blob)

    # Stricter baseline: items need to AFFIRMATIVELY demonstrate diagrammability.
    # Pure-event news ("X acquired Y", "stock dropped") shouldn't pass even
    # with no negative hits. Lowered base from 30 -> 15 to force positive signal.
    score = 15
    score += min(wf_hits * 25, 50)
    score += min(threat_hits * 30, 60)
    if has_versus:
        score += 25  # bumped: "X vs Y" is a high-confidence comparison signal
    score -= min(nondia_hits * 25, 75)

    score = max(0, min(100, score))
    breakdown = {
        "workflow_hits": wf_hits,
        "threat_hits": threat_hits,
        "non_diagram_hits": nondia_hits,
        "has_versus": int(has_versus),
        "final": score,
    }
    return score, breakdown


SUITABILITY_THRESHOLD = 40


def pick_daily_mix(items: list[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
    """Pick the top diagram-suitable item per lane for today's render mix.

    Filters out items that score below SUITABILITY_THRESHOLD on
    motion-diagram suitability (event news with no workflow / comparison /
    threat path). A skipped lane returns None.

    Returns {"news": item|None, "education": item|None, "security": item|None}.
    """
    buckets = rank_candidates(items)
    picks: dict[str, dict[str, Any] | None] = {lane: None for lane in VALID_LANES}
    for lane in VALID_LANES:
        for candidate in buckets[lane]:
            # The NEWS lane renders as a recap (NewsRecapVideo), NOT a motion
            # diagram, so the diagram-suitability gate does not apply — take the
            # freshest-ranked item straight away. (The gate is a leftover from when
            # every lane went through the diagram renderer; routing split 2026-05-30.)
            # This is what makes "news always picks the newest" actually hold.
            if lane == "news":
                candidate["_suitability"] = 100
                candidate["_suitability_breakdown"] = {"news_exempt": 1}
                picks[lane] = candidate
                break
            # Operator-injected topics bypass suitability scoring (they vouched)
            if candidate.get("_suitability_override"):
                candidate["_suitability"] = 100
                candidate["_suitability_breakdown"] = {"manual_override": 1}
                picks[lane] = candidate
                break
            score, breakdown = score_suitability(candidate)
            candidate["_suitability"] = score
            candidate["_suitability_breakdown"] = breakdown
            if score >= SUITABILITY_THRESHOLD:
                picks[lane] = candidate
                break  # take the top suitable item for this lane
    return picks


__all__ = [
    "classify_lane",
    "rank_candidates",
    "pick_daily_mix",
    "score_suitability",
    "SECURITY_KEYWORDS",
    "EDUCATION_KEYWORDS",
    "NEWS_KEYWORDS_REINFORCE",
    "WORKFLOW_KEYWORDS",
    "NON_DIAGRAM_KEYWORDS",
    "THREAT_KEYWORDS",
    "SUITABILITY_THRESHOLD",
]
