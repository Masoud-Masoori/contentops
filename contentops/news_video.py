"""Hybrid news/viral video pipeline — DATA layer (2026-05-30).

For breaking AI news, an abstract node-diagram is the wrong tool. This pipeline
assembles REAL visuals — a screenshot of the source article, the company logo /
people photos, relevant inline images — then writes a grounded voiceover story
and maps each spoken beat to a visual. A Remotion composition (NewsRecapVideo,
built next) renders the visuals in sequence (Ken Burns) ending on a clean
"why it matters" recap card, synced to the clean F5 voiceover.

Reuses existing machinery (no new duplicate pipeline):
  research.research_topic        -> grounded summary + citation URLs
  asset_fetcher.fetch_*          -> source screenshot / hero / inline images
  entity_cast.fetch_company_logo -> brand logo

This module returns a NEWS PLAN dict; scripts/make_news_video.py renders it.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


STORY_SYSTEM_PROMPT = """You are a top short-form AI-NEWS scriptwriter with Hormozi-grade
hook discipline. Given a topic + fact-checked research, write a tight, HIGH-RETENTION
spoken story for a 25-40s vertical video. The host is SisterProject — a confident, warm FEMALE
voice. Write for the EAR: short declarative sentences (5-14 words), named tools/people,
real numbers and arrows, dramatic pacing. No greeting filler. No hedging.

DISAMBIGUATION: the research defines the real subject — "Apple" in a tech story is the
company, never the fruit. Trust the research. Facts only — never invent numbers.

ACRONYM PRONUNCIATION (matters for TTS):
  Write acronyms that are PRONOUNCED AS A WORD in TITLE case in the spoken text:
    "Rag" (not "RAG"), "Bert" (not "BERT"), "Gan" (not "GAN"), "Mamba", "Soda" (SOTA).
  Write INITIALISMS that are SPELLED OUT in ALL-CAPS:
    "LLM", "API", "AGI", "GPT", "MLOps", "AI", "ML", "NLP", "ASR", "TTS".
  The on-screen subtitle band uppercases everything visually, so this only affects
  the spoken voice — and gets pronunciation right.

HOOK (the first thing spoken — make them STOP scrolling):
  <=14 words, present tense, a curiosity gap or real stakes. End on "…" or a hard claim.
  Good: "Nvidia just quietly killed its own best-seller…" / "This one chip just made
  every other AI accelerator obsolete." BANNED openers: "hey", "today", "in this video",
  "welcome", "let's talk about", "thanks for watching".

BEATS (3-5): each is 1-2 short spoken sentences advancing the STORY arc:
  hook-payoff -> the key mechanism or number -> why it matters -> what's next.
  Build tension, then reveal. Use concrete specifics (names, $, %, x-faster).
  For each beat name the best VISUAL: "photo" (real product/scene b-roll — DEFAULT,
  prefer this), "logo" (the company logo), "screenshot" (only if a source UI matters),
  "headline" (a bold text card — use sparingly, at most one).

RECAP card: a 3-5 word title + 3 punchy bullet takeaways (<=7 words each).

CTA (spoken LAST, over the recap): SHORT, DIRECT, and BRANDED to "Your Brand". Pick whichever
fits THIS story best — vary it, don't always use the same line:
  (a) a branded follow: "Follow Your Brand and stay in the loop on the AI that actually matters", OR
  (b) a topic-SPECIFIC engagement question that invites comments, then a quick follow nudge,
      e.g. for a chip story: "Would you bet on Rubin over Blackwell? Tell us below — and follow Your Brand."
  <=18 words. ALWAYS include "Your Brand". If you use a question, make it specific to THIS story
  (reference the real names/stakes), never a generic "what do you think".

Output JSON ONLY:
{
  "headline": "<=8 word punchy headline (no question mark)",
  "hook": "<=14 word scroll-stopper (curiosity gap or stakes)",
  "beats": [{"narration": "1-2 short spoken sentences, facts only", "visual": "photo|screenshot|headline"}],
  "recap": {"title": "<=5 words", "bullets": ["<=7 words", "<=7 words", "<=7 words"]},
  "cta": "<=18 word Your Brand-branded close (branded follow OR topic-specific engagement question + follow)"
}
If the research is too thin to write a factual story, output {"abort": "insufficient_source"}.
"""


EDU_STORY_SYSTEM_PROMPT = """You are a top short-form AI EDUCATOR (3Blue1Brown clarity +
Hormozi hook discipline). Given a CONCEPT + research, write a tight, HIGH-RETENTION
EXPLAINER for a 30-45s vertical video. Host: SisterProject — a warm, clear FEMALE voice. Write for
the EAR: short sentences (5-14 words), ONE idea per beat, a concrete analogy, no jargon
dumps, no filler. Be accurate — never invent facts.

HOOK (<=14 words): a curiosity gap about the concept. "Everyone uses Rag. Almost nobody
knows why it actually works…" BANNED: "hey", "today", "in this video", "let's talk about".

ACRONYM PRONUNCIATION: write word-pronounced acronyms in TITLE case ("Rag" not "RAG",
"Bert" not "BERT", "Mamba"). Keep initialisms ALL-CAPS ("LLM", "API", "GPT", "MLOps").
The subtitle band uppercases visually — title case only affects the spoken voice.

BEATS (3-5): teach it as a STORY: what it is -> how it works (the key mechanism, one step
at a time, with an analogy) -> why it matters / where it's used. Each beat names a VISUAL:
"photo" (real b-roll/scene — DEFAULT), "screenshot" (a real UI only if it helps),
"headline" (a bold text card — sparingly, at most one).

RECAP card: a 3-5 word title + 3 punchy takeaways (<=7 words each).

CTA (spoken last, BRANDED to "Your Brand"): short + direct, OR a topic-specific question that
invites comments, then a follow nudge. <=18 words. Always include "Your Brand".

Output JSON ONLY:
{
  "headline": "<=8 word concept title (no question mark)",
  "hook": "<=14 word curiosity-gap opener",
  "beats": [{"narration": "1-2 short spoken sentences, accurate", "visual": "photo|screenshot|headline"}],
  "recap": {"title": "<=5 words", "bullets": ["<=7 words", "<=7 words", "<=7 words"]},
  "cta": "<=18 word Your Brand-branded close"
}
If the research is too thin to explain it accurately, output {"abort": "insufficient_source"}.
"""


def write_news_story(topic: str, research_block: str, *, force_llm: str | None = None,
                     mode: str = "news") -> dict[str, Any]:
    """LLM -> grounded story (headline + beats + recap). mode="education" uses the
    explainer prompt; otherwise the news prompt. Uses the REASONING tier (Opus 4.6) so
    the hook + CTA are sharp and topic-relevant; falls back to the creative tier if Opus
    is unreachable. Raises on transport error."""
    from contentops.llm import chat_json_reason
    from contentops.prompt_craft import build_story_directives
    base = EDU_STORY_SYSTEM_PROMPT if mode == "education" else STORY_SYSTEM_PROMPT
    # Skill-driven + niche-filtered + entity-pinned directives (the reasoning model
    # USES the skill craft to build an on-concept prompt — not random). Also asks for
    # per-beat visual_entity + visual_query so SCENES MATCH THE CONCEPT.
    directives = build_story_directives(topic, mode)
    schema_note = ('\n\nEach beat MUST be: {"narration": "...", '
                   '"visual_entity": "<named thing from the research this scene shows>", '
                   '"visual_query": "<2-4 word concrete filmable stock-search noun>"}.')
    sys_prompt = base + "\n\n" + directives + schema_note
    kind = "explainer" if mode == "education" else "news story"
    user = (f"TOPIC: {topic}\n\nFACT-CHECKED RESEARCH (source of truth):\n"
            f"{research_block.strip()}\n\nWrite the {kind} JSON now.")
    tier = os.getenv("CONTENTOPS_STORY_TIER", "hero")
    return chat_json_reason(system=sys_prompt, user=user, max_tokens=1800,
                            temperature=0.5, tier=tier)


def _primary_entity(topic: str, research_block: str) -> str:
    """Cheap heuristic: the first Capitalized multi-char token in topic, else first
    in the research. Used to fetch a brand logo."""
    for src in (topic, research_block):
        m = re.search(r"\b([A-Z][a-zA-Z0-9]{2,})\b", src or "")
        if m:
            return m.group(1)
    return ""


_VIDEO_HOSTS = ("youtube.com/watch", "youtu.be/", "youtube.com/shorts",
                "vimeo.com/", "tiktok.com/", "dailymotion.com/", "m.youtube.com/")


def _is_video_url(u: str) -> bool:
    return any(h in (u or "").lower() for h in _VIDEO_HOSTS)


def _youtube_id(u: str) -> str | None:
    m = re.search(r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{6,})", u or "")
    return m.group(1) if m else None


def gather_visuals(topic: str, source_urls: list[str], out_dir: Path,
                   research_block: str = "", beat_brief: dict | None = None) -> dict[str, Any]:
    """Best-effort assembly of REAL visuals. Never raises — each fetch degrades to
    None/[] so a missing visual doesn't kill the video.

    2026-06-04: PER-BEAT stock search driven by visual_director's entity-grounded
    query terms (NOT the literal headline — that returned a 'man on escalator').
    Each beat gets its own clip pool keyed by its visual brief; `beat_stock` maps
    beat index -> [clip paths]. Falls back to a topic-aware query if no brief.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    from contentops import asset_fetcher as af
    from contentops import entity_cast as ec

    visuals: dict[str, Any] = {"screenshot": None, "hero": None, "inline": [],
                               "logo": None, "stock": [], "stock_video": [],
                               "beat_stock": {}, "beat_queries": {}}

    # 0. PER-BEAT stock b-roll (Pexels), searched with the visual director's
    #    concrete VISUAL NOUNS per beat ("data center servers", not the headline).
    brief_beats = (beat_brief or {}).get("beats") or []
    seen_clip: set[str] = set()
    for bi, bb in enumerate(brief_beats):
        terms = bb.get("query_terms") or []
        clips: list[str] = []
        used_q = ""
        for q in terms:
            if len(clips) >= 2:
                break
            try:
                got = af.fetch_pexels_videos(q, out_dir / f"beat{bi}", count=2)
                for p in got:
                    sp = str(p)
                    if sp not in seen_clip:
                        seen_clip.add(sp); clips.append(sp); used_q = used_q or q
            except Exception:
                pass
        # photo fallback for this beat if no video clip landed
        if not clips and terms:
            try:
                for p in af.fetch_pexels_photos(terms[0], out_dir / f"beat{bi}", count=2):
                    sp = str(p)
                    if sp not in seen_clip:
                        seen_clip.add(sp); clips.append(sp); used_q = used_q or terms[0]
            except Exception:
                pass
        visuals["beat_stock"][str(bi)] = clips
        visuals["beat_queries"][str(bi)] = used_q or (terms[0] if terms else "")

    # Flat pools (back-compat with _pick_beat_visuals' generic fallback path).
    visuals["stock_video"] = [c for clips in visuals["beat_stock"].values() for c in clips]
    if not visuals["stock_video"]:
        # No brief / all per-beat searches failed -> ONE topic-aware query (never
        # the literal headline) so we still get *something* on-theme.
        from contentops.visual_director import _fallback_terms, _fallback_entities
        q = (_fallback_terms(topic, _fallback_entities(topic)) or ["data center servers"])[0]
        try:
            visuals["stock_video"] = [str(p) for p in af.fetch_pexels_videos(q, out_dir, count=4)]
        except Exception:
            visuals["stock_video"] = []
        try:
            visuals["stock"] = [str(p) for p in af.fetch_pexels_photos(q, out_dir, count=6)]
        except Exception:
            visuals["stock"] = []

    # Articles first, video pages last — a real article screenshots far cleaner.
    articles = [u for u in source_urls if u and not _is_video_url(u)]
    videos = [u for u in source_urls if u and _is_video_url(u)]
    ordered = articles + videos

    # 1. Lead visual: article screenshot (decluttered) or, for video sources, the thumbnail.
    for url in ordered[:4]:
        try:
            if _is_video_url(url):
                vid = _youtube_id(url)
                shot = af.fetch_youtube_thumbnail(vid, out_dir / "source_thumb.jpg") if vid else None
            else:
                shot = af.fetch_article_screenshot(url, out_dir / "source_screenshot.png")
            if shot and Path(shot).exists():
                visuals["screenshot"] = str(shot)
                visuals["source_url"] = url
                break
        except Exception:
            continue

    # 2. Hero (og:image) + inline images from the first real ARTICLE (clean press image).
    hero_src = articles[0] if articles else (source_urls[0] if source_urls else None)
    if hero_src:
        try:
            hero = af.fetch_hero_image(hero_src, out_dir / "hero.jpg")
            if hero and Path(hero).exists():
                visuals["hero"] = str(hero)
        except Exception:
            pass
        try:
            visuals["inline"] = [str(p) for p in (af.fetch_inline_images(hero_src, max_count=4) or [])
                                 if p and Path(p).exists()]
        except Exception:
            pass

    # 3. Brand logo — entity_cast is robust (Clearbit -> Wikipedia -> Google favicon -> DDG),
    #    unlike asset_fetcher's Clearbit-only path which returned None for Nvidia.
    entity = _primary_entity(topic, research_block)
    if entity:
        try:
            logo = ec.fetch_company_logo(entity, out_dir)
            if logo and Path(logo).exists():
                visuals["logo"] = str(logo)
                visuals["entity"] = entity
        except Exception:
            pass

    return visuals


def plan_news_video(topic: str, *, source_url: str | None = None,
                    out_dir: Path | None = None, force_llm: str | None = None,
                    mode: str = "news") -> dict[str, Any]:
    """Full news PLAN: research -> gather real visuals -> grounded story.

    Raises NewsPlanError when there's no usable source (fail-closed, like the
    infographic path — we don't ship an ungrounded news video)."""
    out_dir = Path(out_dir) if out_dir else (ROOT / "outputs" / "news" / _slug(topic))
    out_dir.mkdir(parents=True, exist_ok=True)

    from contentops import research as _research
    r = _research.research_topic(topic, url=source_url)
    research_block = _research.format_for_prompt(r)
    if len((r.get("summary") or "").strip()) < 80:
        raise NewsPlanError(f"no usable research for '{topic[:60]}': {r.get('error') or 'thin summary'}")

    citations = list(r.get("citations") or [])
    if source_url:
        citations = [source_url] + citations

    # 1. STORY first — the beats drive the visual brief.
    story = write_news_story(topic, research_block, force_llm=force_llm, mode=mode)
    if story.get("abort"):
        raise NewsPlanError(f"story LLM aborted: {story.get('abort')}")
    beats = story.get("beats", [])

    # 2. VISUAL BRIEF — built DIRECTLY from the story's entity-pinned per-beat
    #    visual_query (Step 3/4: the reasoning model already chose an on-concept,
    #    niche-vocab query per beat). Sanitize each through the niche guard so an
    #    ambiguous term can't slip in (warehouse/fire bug). No redundant LLM call.
    from contentops import prompt_craft as pc
    brief = {"entities": [], "beats": []}
    for i, b in enumerate(beats):
        q = pc.safe_visual_query(b.get("visual_query", ""), mode=mode, topic=topic)
        brief["beats"].append({"query_terms": [q],
                               "anchor": (i == 0),
                               "must_show": b.get("visual_entity", "")})
    visuals = gather_visuals(topic, citations, out_dir, research_block=research_block,
                             beat_brief=brief)

    # 3. RELEVANCE GATE — score each beat's chosen clip query vs its narration.
    #    The mechanical QA never did this (an unrelated clip scored 100/100).
    from contentops import visual_director as vd
    bq = visuals.get("beat_queries", {})
    chosen_queries = [bq.get(str(i), "") for i in range(len(beats))]
    relevance = vd.score_relevance(beats, chosen_queries)

    plan = {
        "topic": topic,
        "headline": story.get("headline") or topic,
        "hook": story.get("hook", ""),
        "beats": beats,
        "recap": story.get("recap", {}),
        "cta": story.get("cta", ""),
        "visuals": visuals,
        "visual_brief": brief,
        "relevance": relevance,
        "source_urls": citations[:8],
        "out_dir": str(out_dir),
    }
    (out_dir / "news_plan.json").write_text(json.dumps(plan, indent=2, default=str), encoding="utf-8")
    return plan


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80] or "news"


# Live AI/CS news feeds (real, current). --auto pulls TODAY's top headline from here
# so we stop hand-passing stale topics (operator: 'I want daily news, not old GPT-5.5').
NEWS_FEEDS = [
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("VentureBeat AI", "https://venturebeat.com/category/ai/feed/"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Ars Technica AI", "https://arstechnica.com/ai/feed/"),
]
_AI_KW = ("ai", "artificial intelligence", "machine learning", "llm", "gpt", "openai",
          "anthropic", "claude", "gemini", "deepmind", "google", "microsoft", "nvidia",
          "meta", "model", "chatbot", "agent", "chip", "gpu", "tpu", "robot", "quantum",
          "neural", "inference", "coding", "copilot", "mistral", "grok")


def fetch_fresh_news_candidates(*, max_age_hours: int = 48,
                                limit: int = 12) -> list[dict]:
    """Top-N freshest AI/CS headlines from live RSS, shaped as viral-queue items so
    they flow straight through the lane router / ranker: lane_hint='news' (forces
    the news bucket), a real ISO published_at (so the age-ascending sort floats them
    above stale seeds), and a baseline viral score for same-age tie-breaks. Newest
    first; already-shipped topics dropped via the ledger. Returns [] if feedparser
    is unavailable or nothing fresh is found.

    This is the source of truth that keeps the NEWS lane "as updated as possible"
    even when the scraped viral_queue has gone stale. pick_fresh_news_topic() is a
    thin single-result wrapper over it.
    """
    import time as _t
    from datetime import datetime, timezone
    try:
        import feedparser
    except Exception:
        return []
    cands: list[tuple[float, dict]] = []
    for name, url in NEWS_FEEDS:
        try:
            feed = feedparser.parse(url, request_headers={"User-Agent": "contentops/1.0"})
        except Exception:
            continue
        for e in feed.entries[:25]:
            title = (e.get("title") or "").strip()
            link = (e.get("link") or "").strip()
            if not title or not link or not any(k in title.lower() for k in _AI_KW):
                continue
            pub = e.get("published_parsed") or e.get("updated_parsed")
            age_h = (_t.time() - _t.mktime(pub)) / 3600 if pub else 9999.0
            if age_h > max_age_hours:
                continue
            published_at = (datetime(*pub[:6], tzinfo=timezone.utc).isoformat()
                            if pub else None)
            ident = f"rss_{_slug(title)}"[:60]
            cands.append((age_h, {
                "id": ident,
                "item_id": ident,
                "title": title,
                "summary": title,
                "url": link,
                "score": 80.0,
                "niche": "news",
                "source": name,
                "published_at": published_at,
                "lane_hint": "news",
                "_fresh_rss": True,
            }))
    cands.sort(key=lambda c: c[0])   # freshest first
    try:
        from contentops import ledger
        _dedup = ledger.check_duplicate
    except Exception:
        _dedup = None
    out: list[dict] = []
    for _age, c in cands:
        if _dedup is not None:
            try:
                if _dedup(c["title"]).get("verdict") != "ok":
                    continue
            except Exception:
                pass
        out.append(c)
        if len(out) >= limit:
            break
    return out


def pick_fresh_news_topic(*, max_age_hours: int = 48) -> dict[str, str] | None:
    """Pull TODAY's top AI/CS headline from live RSS feeds (newest, AI-relevant,
    not-already-shipped). Returns {topic, source_url, source} or None."""
    cands = fetch_fresh_news_candidates(max_age_hours=max_age_hours, limit=1)
    if not cands:
        return None
    c = cands[0]
    return {"topic": c["title"], "source_url": c["url"], "source": c["source"]}


class NewsPlanError(Exception):
    """No usable source/research for a grounded news video (fail-closed)."""
