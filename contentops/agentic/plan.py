"""PLAN phase — given world state, decide the NEXT action.

Output is a structured `PlannedAction` the executor can run:
  {
    "type": "make_animated_infographic",   # action type
    "topic": "...",
    "template": "rag_flow",                 # or agent_stack / news_breakdown / etc.
    "voice": "f5",                          # or edge / sapi
    "target_platforms": ["linkedin", "x"],
    "rationale": "Why this action now",
    "viral_queue_id": "...",                # if sourced from queue
  }

The planner uses a hybrid: hard rules first (cheap), LLM tiebreaker for novel
cases (uses Opus if OAuth fresh, else Gemini, else local Qwen).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .catalog import list_by_kind
from .. import ledger

ROOT = Path(__file__).resolve().parents[2]


# ─── Hard rules (cheap, deterministic) ───────────────────────────────────────

def _keyword_route_template(title: str, niche: str = "") -> str:
    """Pick a template based on keyword match in title/niche."""
    t = (title + " " + (niche or "")).lower()
    if any(k in t for k in ("rag", "retrieval", "vector", "embedding")):
        return "rag_flow"
    if any(k in t for k in ("agent", "agentic", "autonomous", "ai stack")):
        return "agent_stack"
    if any(k in t for k in ("architecture", "stack", "platform", "system",
                             "devops", "infrastructure")):
        return "dense_architecture"  # the new sectioned panel template
    if any(k in t for k in ("news", "breaking", "launched", "announced",
                             "released")):
        return "news_breakdown"
    return "architecture_map"  # safe default


def _is_unverifiable(item: dict) -> tuple[bool, str]:
    """2026-05-21 ANTI-HALLUCINATION FILTER.

    Reject items the agent can't safely post about because:
    1. Title is a question/rumor (ends with "?", contains "allegedly",
       "rumor", "leaked", "claims", "reportedly")
    2. URL is from a speculation platform (Bluesky personal posts, Reddit
       discussion threads) with no scraped article body
    3. Summary is empty/metadata-only (no actual content to ground the LLM)

    Misinformation cost: brand damage is permanent. Skipping a viral item
    is cheap. Default to skip when uncertain."""
    title = (item.get("title") or "").strip()
    url = (item.get("url") or "").lower()
    summary = (item.get("summary") or item.get("text") or "").strip()

    # Rule 1: speculation in title
    speculation_markers = ["?", "allegedly", "rumor", "rumour", "leaked",
                           "reportedly", "claims", "speculation"]
    title_lower = title.lower()
    for m in speculation_markers:
        if m == "?" and title.endswith("?"):
            return True, f"title ends with '?' — speculation/question"
        if m != "?" and m in title_lower:
            return True, f"speculation marker '{m}' in title"

    # Rule 2: low-credibility source patterns
    weak_sources = ["bsky.app/profile", "reddit.com/r/", "twitter.com/",
                    "x.com/"]   # personal-account social posts
    for ws in weak_sources:
        if ws in url:
            # Allowed IF we have a scraped body. Otherwise reject.
            if len(summary) < 200 or summary.startswith("score=") or summary.startswith("comments="):
                return True, f"source {ws} + no scraped article body (summary too thin)"

    # Rule 3: empty / metadata-only summary
    if len(summary) < 80 and not summary.lower().startswith("http"):
        # Need some content to ground the LLM. Pure metadata isn't enough.
        if summary.startswith("score=") or summary == "" or "comments=" in summary[:30]:
            return True, "no scraped body — only score/comment metadata"

    return False, ""


# ── Topic quality: reject junk, boost the "cool" beats the operator wants ────
# Operator 2026-06-04: it shipped a "Moon Owls NFT" video. Wanted instead:
# quantum / quantum-AI / bio-AI, AI-hardware partnerships (Nvidia x Microsoft
# local-AI chips), robotics (China's $8k robot, Tesla Optimus), real AI/ML.

# Hard reject — never worth a video (low-signal hype / spam categories).
TOPIC_REJECT = (
    "nft", "airdrop", "meme coin", "memecoin", "shitcoin", "giveaway", "presale",
    "pump", "to the moon", "moon owls", "free mint", "whitelist", "token drop",
    "casino", "betting odds", "onlyfans", "crypto giveaway",
)

# Boost — the beats the operator explicitly called "cool". Higher = picked first.
TOPIC_BOOST = {
    # quantum
    "quantum": 40, "qubit": 35, "quantum ai": 45,
    # AI hardware / partnerships
    "nvidia": 30, "blackwell": 30, "rubin": 28, "tpu": 25, "gpu": 18, "chip": 22,
    "microsoft": 18, "datacenter": 18, "local ai": 30, "on-device": 25, "accelerator": 22,
    # robotics
    "robot": 38, "robotics": 38, "humanoid": 40, "optimus": 38, "tesla bot": 40,
    "boston dynamics": 35, "figure": 22,
    # bio / science AI
    "bio ai": 42, "biotech": 30, "alphafold": 38, "protein": 25, "drug discovery": 32,
    "fusion": 30, "neuralink": 35, "brain-computer": 35,
    # frontier AI labs / models (still cool, lower boost)
    "openai": 14, "anthropic": 14, "deepmind": 16, "gemini": 12, "agi": 20,
    "breakthrough": 18, "world model": 22, "reasoning model": 18,
}

# RELEVANCE ALLOWLIST (news lane): operator wants news ONLY about the major AI
# players/themes. A news item must mention at least one of these or it's skipped.
# Broad enough to cover the real ecosystem so a slow news day isn't starved.
TOPIC_REQUIRE_NEWS = (
    # labs / products
    "openai", "chatgpt", "gpt", "sora", "anthropic", "claude", "google", "gemini",
    "deepmind", "microsoft", "copilot", "azure ai", "meta ai", "llama", "mistral",
    "xai", "grok", "nvidia", "amazon", "aws", "apple intelligence", "perplexity",
    "hugging face", "stability", "midjourney", "runway", "cohere", "databricks",
    # themes the operator called out
    "ai", " ml ", "llm", "agent", "robot", "humanoid", "optimus", "quantum",
    "bio ai", "biotech", "alphafold", "neuralink", "fusion", "chip", "gpu", "tpu",
    "datacenter", "model", "agi", "inference", "training",
)


def _is_ai_relevant(title: str, niche: str = "") -> bool:
    """True if a NEWS topic is about a major AI player/theme (allowlist)."""
    t = f"{title or ''} {niche or ''}".lower()
    return any(k in t for k in TOPIC_REQUIRE_NEWS)


def _topic_quality(title: str, niche: str = "", *, require_relevant: bool = False) -> tuple[bool, int, str]:
    """Return (allowed, boost, reason). allowed=False -> never make a video.
    boost reorders candidates. require_relevant (news lane) also enforces the
    AI-relevance allowlist so off-topic news is skipped (rule: only AI news)."""
    t = (title or "").lower()
    for bad in TOPIC_REJECT:
        if bad in t:
            return False, 0, f"low-signal topic ('{bad}') — not video-worthy"
    if require_relevant and not _is_ai_relevant(title, niche):
        return False, 0, "not about a major AI player/theme (news allowlist) — skipped"
    boost = 0
    hits: list[str] = []
    for kw, pts in TOPIC_BOOST.items():
        if kw in t or kw in (niche or "").lower():
            boost += pts
            hits.append(kw)
    return True, boost, (f"boost+{boost} ({', '.join(hits[:4])})" if boost else "")


def _recent_abandoned_queue_items(limit: int = 80) -> tuple[set[str], set[str]]:
    """Topics/queue ids that recently failed hard enough to abandon.

    Without this guard, a high-scoring render timeout can pin the loop on the
    same item every cycle and starve the approved queue.
    """
    try:
        from .memory import recall_outcomes
        outcomes = recall_outcomes(limit=limit)
    except Exception:
        return set(), set()
    topics: set[str] = set()
    queue_ids: set[str] = set()
    for rec in outcomes:
        action = rec.get("action") or {}
        ev = rec.get("evaluation") or {}
        ex = rec.get("exec") or {}
        abandoned = ev.get("verdict") == "abandon" or bool(ex.get("error"))
        if not abandoned:
            continue
        topic = (action.get("topic") or "").strip().lower()
        qid = (action.get("viral_queue_id") or "").strip()
        if topic:
            topics.add(topic)
        if qid:
            queue_ids.add(qid)
    return topics, queue_ids


def _pick_topic_from_queue(state: dict) -> tuple[str | None, dict | None]:
    """Pick the best viral queue item we haven't shipped — rejecting junk topics
    and prioritizing the operator's preferred beats (quantum / AI-hardware /
    robotics / bio-AI). Also applies the unverifiable-content + dedup filters."""
    top_items = state.get("viral_top_5", [])
    if not top_items:
        return None, None
    used_topics: set[str] = set()
    failed_topics, failed_queue_ids = _recent_abandoned_queue_items()
    failed_topics.update(
        str(t).strip().lower()
        for t in state.get("recent_abandoned_topics", [])
        if str(t).strip()
    )
    failed_queue_ids.update(
        str(q).strip()
        for q in state.get("recent_abandoned_queue_ids", [])
        if str(q).strip()
    )
    queue_dir = ROOT / "data" / "motion_diagram_approval_queue"
    if queue_dir.is_dir():
        for d in queue_dir.iterdir():
            mf = d / "manifest.json"
            if mf.exists():
                try:
                    data = json.loads(mf.read_text(encoding="utf-8"))
                    t = data.get("topic") or ""
                    if t:
                        used_topics.add(t.strip().lower())
                except Exception:
                    continue
    # Re-rank: reject junk topics, then sort by (viral score + cool-beat boost)
    # so quantum / AI-hardware / robotics / bio-AI win over generic items.
    ranked: list[tuple[float, dict]] = []
    for item in top_items:
        title = (item.get("title") or "").strip()
        if not title:
            continue
        niche = (item.get("niche") or "").lower()
        # Education/system-design concepts have no company, so don't require
        # the AI-player allowlist there; everything else is treated as news.
        non_news_niches = {
            "education", "system_design", "terminal_compare", "viral_list",
            "stat_shock", "myth_vs_reality", "security",
        }
        require_relevant = not any(n in niche for n in non_news_niches)
        allowed, boost, why = _topic_quality(title, niche, require_relevant=require_relevant)
        if not allowed:
            print(f"[plan] REJECTED '{title[:60]}' — {why}")
            continue
        ranked.append((float(item.get("score", 0)) + boost, item))
    ranked.sort(key=lambda r: r[0], reverse=True)

    for _rank, item in ranked:
        title = (item.get("title") or "").strip()
        qid = (item.get("id") or "").strip()
        if title.lower() in failed_topics or qid in failed_queue_ids:
            print(f"[plan] SKIPPED '{title[:60]}' — recent abandoned render")
            continue
        if title.lower() in used_topics:
            continue
        unverifiable, reason = _is_unverifiable(item)
        if unverifiable:
            print(f"[plan] SKIPPED '{title[:60]}' — {reason}")
            continue
        # Shipped-ledger dedup (rule #7): never auto-pick a topic we already
        # shipped, or a near-duplicate of one shipped recently. The operator can
        # still force it via override_topic (which bypasses this path) = explicit
        # approval.
        dup = ledger.check_duplicate(title)
        if dup["verdict"] != "ok":
            print(f"[plan] SKIPPED '{title[:60]}' — {dup['verdict']}: {dup['reason']}")
            continue
        return title, item
    return None, None


def _route_voice(state: dict) -> str:
    """Pick voice backend based on environment + recent failures.
    Default: auto (F5 → edge → SAPI fallback chain in voiceover.py)."""
    # If recent rejections mention "robotic" / "electronic", force F5.
    if state.get("rejection_patterns", {}).get("robotic", 0) > 0:
        return "f5"
    return "auto"


def _target_platforms_for_format(template: str) -> list[str]:
    """Decide which social platforms suit this template best.

    2026-05-21: added tiktok and youtube to defaults — operator: '@sisterproject_ai
    has just 1 post, YouTube shorts are getting views but we haven't sent
    new content'. TikTok is 🟠 explicit-approve per CLAUDE.md but operator
    has explicitly approved via 'send all those types to all my socials'.
    """
    all_platforms = ["linkedin", "x", "instagram", "threads", "youtube", "tiktok"]
    if template in ("dense_architecture", "architecture_map"):
        return all_platforms
    if template == "rag_flow":
        return ["linkedin", "x", "youtube", "tiktok"]
    if template == "agent_stack":
        return all_platforms
    if template == "news_breakdown":
        return ["x", "linkedin", "threads", "tiktok"]
    return all_platforms


# ─── Main entry ──────────────────────────────────────────────────────────────

def plan_next_action(state: dict[str, Any], *,
                     override_topic: str | None = None,
                     override_template: str | None = None) -> dict[str, Any]:
    """Produce a single planned action. Returns dict that executor can run."""
    if override_topic:
        topic = override_topic
        queue_item = None
    else:
        topic, queue_item = _pick_topic_from_queue(state)
        if not topic:
            return {
                "type": "noop",
                "rationale": ("viral_queue had no FRESH item (empty, or every "
                              "candidate filtered as duplicate / near-duplicate / "
                              "unverifiable) — nothing fresh to post"),
            }

    if override_template:
        template = override_template
    else:
        niche = (queue_item or {}).get("niche", "")
        template = _keyword_route_template(topic, niche)

    voice = _route_voice(state)
    platforms = _target_platforms_for_format(template)

    # Pick renderer based on quality_tier + recent failures
    renderers = list_by_kind("renderer")
    primary_renderer = next((r for r in renderers
                             if "sectioned_panels" in r["capabilities"]
                             and r["quality_tier"] == 1), renderers[0])

    rationale = (
        f"Top viral-queue item '{topic[:60]}'. Keyword-routed to template "
        f"'{template}'. Voice={voice} (autoresolved). Will dispatch to "
        f"{', '.join(platforms)} after human approval. "
        f"Renderer: {primary_renderer['id']} (tier {primary_renderer['quality_tier']})."
    )

    source_urls = [u for u in [(queue_item or {}).get("url")] if u]

    return {
        "type": "make_animated_infographic",
        "topic": topic,
        "template": template,
        "voice": voice,
        "target_platforms": platforms,
        "renderer_id": primary_renderer["id"],
        "viral_queue_id": (queue_item or {}).get("id"),
        "score": (queue_item or {}).get("score"),
        "source_urls": source_urls,   # provenance -> shipped ledger (rule #7)
        "rationale": rationale,
    }


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    from contentops.agentic.observe import observe_state
    state = observe_state()
    action = plan_next_action(state)
    print(json.dumps(action, indent=2))
