"""ContentOps MCP server.

Exposes the contentops pipeline as MCP tools so any MCP-aware client
(Claude Code, SisterProject, Cursor, Codex, Claude Desktop) can invoke it.

Transport: stdio. Launched as a subprocess by the MCP client.

Register in Claude Code:
    Add to ~/.claude.json (or project `.mcp.json`):
    {
      "mcpServers": {
        "contentops": {
          "command": "./\\\Ideas\\\\contentops-core\\\\.venv\\\\Scripts\\\\python.exe",
          "args": ["-m", "contentops.mcp_server"],
          "type": "stdio"
        }
      }
    }

Register in SisterProject: add the same entry to .\\SisterProject\\.mcp.json.

Tools exposed (14):
  # Pipeline
  contentops_health              -> LLM + Postiz reachability
  contentops_run_pipeline        -> scrape + score + script + enqueue (full pass)
  contentops_scrape              -> scrape one niche
  contentops_score               -> score one niche
  contentops_generate_scripts    -> generate scripts for top-scored items in a niche
  # Data
  contentops_list_items          -> recent scraped items
  contentops_list_scripts        -> recent generated scripts
  contentops_show_script         -> full script by id
  # Creator intelligence
  contentops_harvest_creator     -> IG creator harvest + pattern extraction
  contentops_list_patterns       -> learned patterns across all tracked creators
  contentops_update_skills       -> push learnings into scene-gen/voice-dir/edit-choreo/video-prod skills
  # Production handoff
  contentops_enqueue_script      -> move a script into the production queue
  contentops_queue_status        -> pending/in_progress/done/failed counts
  contentops_produce_next        -> pop next pending script and invoke Claude to produce it
"""
from __future__ import annotations

import json
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import (
    browser_publisher,
    creator_harvest,
    db,
    influencers,
    llm,
    production_queue,
    scraper,
    signals,
    skill_updater,
    viral,
)
# 2026-06-09: orchestrator / produce / scripts were removed in the 2026-05-30
# "3-lane cleanup" (commit aa918b4) but their imports + call-sites were left
# dangling here, which made `python -m contentops.mcp_server` crash on import
# (ImportError: cannot import name 'orchestrator') -> contentops MCP "Connection
# closed". The pipeline they implemented now lives in contentops.agentic (the
# OODA loop, run by ContentOps_Agentic_24x7) and the per-lane writers
# scripts/make_news_video.py + scripts/make_diagram_video.py. The three tools
# below are repointed to honest deprecation pointers rather than re-importing
# deleted modules; live posting stays gated behind the agentic cron, not an MCP
# tool an agent could fire unattended.

mcp = FastMCP("contentops")


# -------------------- PIPELINE --------------------

@mcp.tool()
def contentops_health() -> dict[str, Any]:
    """Check reachability of the local LLM.

    Returns dict {llm: bool, niches: list[str]}. (Postiz removed — posting is
    browser-only via browser_publisher / cdp_posters.)
    """
    return {
        "llm": llm.health(),
        "niches": list(scraper.load_niches().keys()),
        "llm_base_url": llm.BASE_URL,
        "llm_model": llm.MODEL,
    }


@mcp.tool()
def contentops_run_pipeline(
    scripts_per_niche: int = 3,
    min_score: float = 70.0,
    refresh_influencers: bool = False,
) -> dict[str, Any]:
    """Run one full pipeline pass across all configured niches.

    Does: scrape + score + viral-detect + script + (optional) influencer refresh + auto-enqueue for production.
    This is what the hourly scheduled task invokes — you can call it on demand.

    Args:
        scripts_per_niche: max scripts generated per niche this pass (default 3)
        min_score: only script items scoring at or above this (default 70)
        refresh_influencers: if true, also re-scan configured YT creators for new videos
    """
    # 2026-06-09: orchestrator.run_once was removed in the 3-lane cleanup. The
    # full pipeline pass now lives in the agentic OODA loop. We do NOT spawn it
    # from here (it dispatches to live social accounts; that must stay on the
    # gated cron / dashboard RUN button, not an unattended MCP call).
    return {
        "ok": False,
        "deprecated": True,
        "moved_to": "python -m contentops.agentic run --max-cycles 1",
        "note": ("Full scrape->score->render->dispatch is the agentic OODA loop "
                 "(ContentOps_Agentic_24x7 cron or dashboard 'RUN'). For the "
                 "non-posting prep only, call contentops_scrape + contentops_score."),
        "requested": {"scripts_per_niche": scripts_per_niche,
                      "min_score": min_score,
                      "refresh_influencers": refresh_influencers},
    }


@mcp.tool()
def contentops_scrape(niche: str) -> dict[str, Any]:
    """Scrape one niche's configured sources for new items (HN / Reddit / GH-trending / RSS).

    Args:
        niche: niche name as defined in niches.yaml (e.g. "AI" or "cybersecurity")
    """
    matched, inserted = scraper.scrape_niche(niche)
    return {"niche": niche, "matched": matched, "inserted": inserted}


@mcp.tool()
def contentops_score(niche: str, limit: int = 30) -> dict[str, Any]:
    """Score unscored items for a niche using the local LLM rubric."""
    n = signals.score_niche(niche, limit=limit)
    return {"niche": niche, "scored": n}


@mcp.tool()
def contentops_generate_scripts(
    niche: str,
    limit: int = 3,
    min_score: float = 70.0,
    platform: str = "tiktok",
) -> dict[str, Any]:
    """Generate short-form scripts for the top N scored items in a niche."""
    # 2026-06-09: scripts.generate_for_niche (the old linear writer) was removed
    # in the 3-lane cleanup. Scripts are now authored inside the per-lane
    # pipelines. Return a pointer instead of crashing.
    return {
        "ok": False,
        "deprecated": True,
        "moved_to": ["scripts/make_news_video.py --topic <t>",
                     "scripts/make_diagram_video.py --topic <t>"],
        "note": "Per-lane pipelines now author their own scripts at render time.",
        "requested": {"niche": niche, "limit": limit,
                      "min_score": min_score, "platform": platform},
    }


# -------------------- DATA --------------------

@mcp.tool()
def contentops_list_items(niche: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
    """List recent scraped items, optionally filtered to one niche."""
    return [dict(r) for r in db.list_items(niche=niche, limit=limit)]


@mcp.tool()
def contentops_list_scripts(limit: int = 25) -> list[dict[str, Any]]:
    """List recent generated scripts (draft, queued, producing, published)."""
    out = []
    for r in db.list_scripts(limit=limit):
        d = dict(r)
        d["hashtags"] = json.loads(d.get("hashtags") or "[]")
        out.append(d)
    return out


@mcp.tool()
def contentops_show_script(script_id: int) -> dict[str, Any] | None:
    """Return one script in full, including item title + url + hashtags."""
    rows = db.list_scripts(limit=1000)
    for r in rows:
        if r["id"] == script_id:
            d = dict(r)
            d["hashtags"] = json.loads(d.get("hashtags") or "[]")
            return d
    return None


# -------------------- CREATOR INTELLIGENCE --------------------

@mcp.tool()
def contentops_harvest_creator(handle: str, max_posts: int = 8) -> dict[str, Any]:
    """Harvest an Instagram creator: download reels + transcribe + vision-analyze + build creator profile.

    Uses yt-dlp first (works for public profiles without login), falls back to instaloader.
    Vision analysis uses the strategy from config/harvest_rubric.py (default: claude_cli).

    Args:
        handle: IG handle WITHOUT the @
        max_posts: max recent reels to fetch this run (default 8)
    """
    return creator_harvest.harvest_creator(handle, max_posts=max_posts)


@mcp.tool()
def contentops_list_patterns(limit: int = 10) -> list[dict[str, Any]]:
    """List learned creative patterns extracted from tracked creators."""
    return influencers.list_patterns(limit=limit)


@mcp.tool()
def contentops_update_skills(handles: list[str] | None = None) -> dict[str, Any]:
    """Append learned creator patterns into Claude skills scene-generation / voice-direction / edit-choreography / video-production.

    Mirrors updates to .\\SisterProject\\skills\\ per the global SKILLS SYNC RULE.
    Each skill gets the slice of the profile relevant to its domain.

    Args:
        handles: optional list of creator handles; if None, uses all tracked profiles
    """
    hs = handles or skill_updater.list_tracked_creators()
    if not hs:
        return {"error": "no tracked creators. Run contentops_harvest_creator first."}
    return skill_updater.update_skills(hs)


# -------------------- PRODUCTION HANDOFF --------------------

@mcp.tool()
def contentops_enqueue_script(script_id: int) -> dict[str, Any]:
    """Move a script into the production queue so Claude picks it up next run."""
    p = production_queue.enqueue(script_id)
    if p is None:
        return {"error": f"script id {script_id} not found"}
    return {"script_id": script_id, "queue_path": str(p)}


@mcp.tool()
def contentops_queue_status() -> dict[str, Any]:
    """Show production queue counts + pending ids."""
    s = production_queue.status_summary()
    s["pending_ids"] = production_queue.pending_ids()
    return s


@mcp.tool()
def contentops_produce_next(creator: str | None = None, timeout: int = 1800) -> dict[str, Any]:
    """Pop the oldest queued script and invoke Claude Code to produce + publish it.

    Uses the user's Claude Max subscription via `claude -p` CLI — no per-token cost.
    Claude loads contentops-director + video-skills-router + voice-direction + scene-generation + edit-choreography + video-qa, produces final.mp4, and pushes to Postiz.

    Args:
        creator: optional tracked creator handle to use as style reference
        timeout: max seconds (default 1800 = 30 min)
    """
    # 2026-06-09: produce.produce_one was removed in the 3-lane cleanup.
    # Production now runs inside the agentic OODA loop (render leg).
    return {
        "ok": False,
        "deprecated": True,
        "moved_to": "python -m contentops.agentic run --max-cycles 1",
        "note": ("Single-script produce+publish was folded into the agentic "
                 "render+dispatch leg; trigger via the gated cron / dashboard."),
        "requested": {"creator": creator, "timeout": timeout},
    }


@mcp.tool()
def contentops_recent_alerts(limit: int = 10) -> list[dict[str, Any]]:
    """Show recent viral-detection alerts (HN engagement, cross-source bloom, high-LLM-score)."""
    return viral.recent_alerts(limit=limit)


@mcp.tool()
def contentops_queue_browser_post(
    script_id: int,
    platforms: list[str],
    video_path: str,
) -> dict[str, Any]:
    """Queue a browser-automation post for a script (uses Claude_in_Chrome during production pickup).

    Zero OAuth / zero API cost. Claude uses the user's already-logged-in Chrome
    to navigate, upload the mp4, paste the caption, and click post on each
    platform.

    Supported platforms: x, instagram, linkedin, tiktok, youtube_shorts, threads, bluesky.

    Args:
        script_id: id of the generated script (from contentops_list_scripts)
        platforms: list of platform names from the supported set
        video_path: absolute path to the final.mp4 file to upload
    """
    s = db.list_scripts(limit=1000)
    row = next((r for r in s if r["id"] == script_id), None)
    if not row:
        return {"error": f"script id {script_id} not found"}
    hashtags = json.loads(row["hashtags"] or "[]")
    try:
        path = browser_publisher.queue_browser_post(
            script_id=script_id,
            platforms=platforms,
            video_path=video_path,
            hook=row["hook"],
            body=row["body"],
            cta=row["cta"],
            hashtags=hashtags,
        )
        return {"ok": True, "script_id": script_id, "job_path": str(path), "targets": platforms}
    except ValueError as e:
        return {"error": str(e)}


@mcp.tool()
def contentops_list_browser_supported() -> list[str]:
    """List platforms with browser-automation recipes available (no OAuth required)."""
    return list(browser_publisher.PLATFORM_RECIPES.keys())


def main() -> None:
    """Entry point for `python -m contentops.mcp_server`."""
    mcp.run()


if __name__ == "__main__":
    main()
