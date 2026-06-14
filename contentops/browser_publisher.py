"""Browser-automation publisher — the "no OAuth, no API cost" path.

Uses the Claude_in_Chrome MCP tools (available to Claude during production pickup)
to navigate the user's already-logged-in browser and click through the native
post UI for each platform. Zero OAuth, zero API fees, even works for X/Twitter.

This module doesn't drive the browser itself — Python doesn't have access to
Claude_in_Chrome. Instead it PREPARES a browser-post job file that Claude
consumes during the production pickup step. Claude then uses its Chrome MCP
tools to execute the steps in the recipe.

Architecture:

    contentops/produce.py  -->  writes browser_jobs/<script_id>.json
                                 (if platform has no Postiz OAuth)
                                     |
                                     v
    Claude (invoked via `claude -p` in produce.py)
                                     |
                                     v
    reads the job JSON, uses Claude_in_Chrome MCP tools to:
      - navigate to platform.com
      - upload the mp4
      - paste caption + hashtags
      - click post
      - verify post URL appears
      - write result back to the job JSON
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
JOBS_DIR = ROOT / "data" / "browser_jobs"
DONE_DIR = JOBS_DIR / "done"
FAILED_DIR = JOBS_DIR / "failed"


# Step recipes — what Claude should do on each platform.
# Kept in Python so we can version and tune them; Claude reads them verbatim
# and executes via mcp__Claude_in_Chrome__* tools.
PLATFORM_RECIPES: dict[str, dict[str, Any]] = {
    "x": {
        "display_name": "X (Twitter)",
        "entrypoint": "https://x.com/home",
        "login_check_selector": "a[href='/compose/post']",
        "steps": [
            "Navigate to https://x.com/home",
            "If not logged in, stop with error 'not_logged_in' — do not attempt to log in",
            "Click the 'Post' button (pencil icon bottom-left OR the compose box at top)",
            "Use the file-upload button (paperclip / image icon) to attach the mp4 at {video_path}",
            "Wait for upload progress bar to reach 100%",
            "Paste the caption text (hook + body + CTA + hashtags joined with newlines) into the text area",
            "Click the 'Post' button in the compose modal",
            "Wait for the composer to close and the new post to appear at top of timeline",
            "Capture the final post URL (click the timestamp on the new post) and return it",
        ],
        "caption_limit": 280,
    },
    "instagram": {
        "display_name": "Instagram Reels",
        "entrypoint": "https://www.instagram.com/",
        "login_check_selector": "svg[aria-label='New post']",
        "steps": [
            "Navigate to https://www.instagram.com/",
            "Click the 'Create' button (plus icon in left sidebar)",
            "Click 'Post' in the dropdown",
            "Drag or click-select the mp4 at {video_path}",
            "Click Next, skip editing/filters (Next again)",
            "In the caption field, paste caption + hashtags",
            "Click 'Share'",
            "Wait for the 'Your reel has been shared' confirmation",
            "Return the post URL from the success screen",
        ],
        "caption_limit": 2200,
    },
    "linkedin": {
        "display_name": "LinkedIn",
        "entrypoint": "https://www.linkedin.com/feed/",
        "login_check_selector": "button[aria-label='Start a post']",
        "steps": [
            "Navigate to https://www.linkedin.com/feed/",
            "Click the 'Start a post' button at the top",
            "In the modal, click the video icon in the toolbar",
            "Upload {video_path}",
            "Wait for video processing to complete",
            "Paste caption + hashtags into the post body",
            "Click 'Post' (bottom-right of the modal)",
            "Wait for the 'Post successful' toast",
            "Capture the new post URL from the feed",
        ],
        "caption_limit": 3000,
    },
    "tiktok": {
        "display_name": "TikTok",
        "entrypoint": "https://www.tiktok.com/upload",
        "login_check_selector": "input[type='file']",
        "steps": [
            "Navigate to https://www.tiktok.com/upload",
            "Click 'Select video' and upload {video_path}",
            "Wait for upload + processing",
            "In the caption field, paste caption + hashtags",
            "Toggle privacy settings as needed (default is Public)",
            "Click 'Post' at bottom of page",
            "Wait for 'Your video is being uploaded' -> 'Video uploaded successfully'",
            "Return the post URL",
        ],
        "caption_limit": 2200,
    },
    "youtube_shorts": {
        "display_name": "YouTube Shorts",
        "entrypoint": "https://studio.youtube.com/",
        "login_check_selector": "ytcp-button[id='create-icon']",
        "steps": [
            "Navigate to https://studio.youtube.com/",
            "Click the 'Create' button -> 'Upload video'",
            "Select the mp4 at {video_path}",
            "In the Details step, set Title = first 100 chars of hook",
            "Paste caption + hashtags into Description",
            "Mark 'Made for kids: No'",
            "Click 'Next' through Video elements (skip) and Checks steps",
            "In Visibility, select 'Public'",
            "Click 'Publish'",
            "Wait for success dialog; capture the Shorts URL",
        ],
        "caption_limit": 5000,
    },
    "threads": {
        "display_name": "Threads",
        "entrypoint": "https://www.threads.net/",
        "login_check_selector": "svg[aria-label='Create']",
        "steps": [
            "Navigate to https://www.threads.net/",
            "Click the 'Create' icon (pen square in left sidebar)",
            "Paste caption into the text area",
            "Click the media icon; upload {video_path}",
            "Wait for upload",
            "Click 'Post'",
            "Return the URL of the new thread",
        ],
        "caption_limit": 500,
    },
    "bluesky": {
        "display_name": "Bluesky",
        "entrypoint": "https://bsky.app/",
        "login_check_selector": "a[aria-label='Compose']",
        "steps": [
            "Navigate to https://bsky.app/",
            "Click the compose button (pencil icon)",
            "Paste caption + hashtags",
            "Click the media icon; upload {video_path}",
            "Click 'Post'",
            "Return the post URL",
        ],
        "caption_limit": 300,
    },
}


def format_caption_for(platform: str, hook: str, body: str, cta: str, hashtags: list[str]) -> str:
    """Build platform-appropriate caption respecting the character limit."""
    recipe = PLATFORM_RECIPES.get(platform, {})
    limit = recipe.get("caption_limit", 2200)
    hash_line = " ".join("#" + h.lstrip("#") for h in hashtags) if hashtags else ""
    full = "\n\n".join(x for x in (hook, body, cta, hash_line) if x)
    if len(full) <= limit:
        return full
    # Trim priority: drop hashtags first, then CTA, then trim body
    minimal = "\n\n".join(x for x in (hook, body, cta) if x)
    if len(minimal) <= limit:
        return minimal
    minimal = f"{hook}\n\n{body}"
    if len(minimal) <= limit:
        return minimal
    return (f"{hook}\n\n{body}")[:limit]


def queue_browser_post(
    script_id: int,
    platforms: list[str],
    video_path: str,
    hook: str,
    body: str,
    cta: str,
    hashtags: list[str],
) -> Path:
    """Write a browser-post job that Claude's production pickup will consume.

    Returns the path to the job file.
    """
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    unknown = [p for p in platforms if p not in PLATFORM_RECIPES]
    if unknown:
        raise ValueError(f"unsupported platforms: {unknown}. Supported: {list(PLATFORM_RECIPES)}")

    targets = []
    for p in platforms:
        recipe = PLATFORM_RECIPES[p]
        caption = format_caption_for(p, hook, body, cta, hashtags)
        # Fill {video_path} placeholder in step text so Claude sees concrete instructions
        steps = [s.format(video_path=video_path) for s in recipe["steps"]]
        targets.append(
            {
                "platform": p,
                "display_name": recipe["display_name"],
                "entrypoint": recipe["entrypoint"],
                "login_check_selector": recipe["login_check_selector"],
                "caption": caption,
                "caption_char_count": len(caption),
                "steps": steps,
                "status": "pending",
                "result": None,
            }
        )

    job = {
        "script_id": script_id,
        "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "video_path": video_path,
        "targets": targets,
    }
    path = JOBS_DIR / f"{script_id}.json"
    path.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def render_brief_section(script_id: int) -> str:
    """Build the markdown block the production brief includes when browser posting is needed.

    Returns a string Claude reads — tells it exactly which MCP tools to call and what to do.
    """
    job_path = JOBS_DIR / f"{script_id}.json"
    if not job_path.exists():
        return ""
    job = json.loads(job_path.read_text(encoding="utf-8"))

    lines = [
        "## Browser publishing (no Postiz, no OAuth)",
        "",
        "For each target below, use the `Claude_in_Chrome` MCP tools to execute the steps.",
        "Key tools: `mcp__Claude_in_Chrome__navigate`, `mcp__Claude_in_Chrome__find`, "
        "`mcp__Claude_in_Chrome__javascript_tool`, `mcp__Claude_in_Chrome__form_input`, "
        "`mcp__Claude_in_Chrome__file_upload`, `mcp__Claude_in_Chrome__computer` (visual click).",
        "",
        f"Video to upload: `{job['video_path']}`",
        "",
    ]
    for t in job["targets"]:
        lines.append(f"### Target: {t['display_name']} ({t['platform']})")
        lines.append("")
        lines.append(f"- Entry URL: {t['entrypoint']}")
        lines.append(f"- Login sentinel: CSS `{t['login_check_selector']}` (must exist, else report not_logged_in)")
        lines.append(f"- Caption ({t['caption_char_count']} chars):")
        lines.append("  ```")
        for line in t["caption"].splitlines():
            lines.append(f"  {line}")
        lines.append("  ```")
        lines.append("- Steps:")
        for i, step in enumerate(t["steps"], 1):
            lines.append(f"  {i}. {step}")
        lines.append("")

    lines.append(
        "After all targets complete (success OR fail), append the per-target "
        f"result to the job file at `data/browser_jobs/{script_id}.json` by "
        "updating each target's `status` field to one of "
        "`posted|not_logged_in|upload_failed|error` and `result.url` to the "
        "public post URL if posted. Then move the job file into `data/browser_jobs/done/`."
    )
    return "\n".join(lines)


def mark_target_result(script_id: int, platform: str, status: str, result: dict[str, Any]) -> None:
    """Claude writes results here via its Python exec; alternately it edits the JSON directly."""
    path = JOBS_DIR / f"{script_id}.json"
    if not path.exists():
        return
    job = json.loads(path.read_text(encoding="utf-8"))
    for t in job["targets"]:
        if t["platform"] == platform:
            t["status"] = status
            t["result"] = result
    path.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")


def finalize_job(script_id: int) -> dict[str, Any]:
    """Move job to done/ or failed/ based on outcome. Returns summary."""
    src = JOBS_DIR / f"{script_id}.json"
    if not src.exists():
        return {"error": "job not found"}
    job = json.loads(src.read_text(encoding="utf-8"))
    ok = [t for t in job["targets"] if t["status"] == "posted"]
    bad = [t for t in job["targets"] if t["status"] not in ("posted", "pending")]
    dest_dir = DONE_DIR if ok else FAILED_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / f"{script_id}.json"
    src.rename(dst)
    return {
        "script_id": script_id,
        "posted_to": [t["platform"] for t in ok],
        "failed_on": [{"platform": t["platform"], "status": t["status"]} for t in bad],
    }


def pending_jobs() -> list[int]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(int(p.stem) for p in JOBS_DIR.glob("*.json") if p.parent == JOBS_DIR)
