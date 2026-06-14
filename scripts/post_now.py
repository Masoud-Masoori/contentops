"""post_now.py — Immediate headful post to Instagram + LinkedIn + X (TwitterAPI.io).

Runs headful browsers so the operator can log in if needed (first time).
Posts:
  1. SisterProject Coder GitHub announcement to LinkedIn
  2. script_20/final.mp4 to Instagram with SisterProject Coder caption
  3. SisterProject Coder tweet via TwitterAPI.io

Usage:
    .venv\\Scripts\\python.exe scripts/post_now.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import requests
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv; load_dotenv(ROOT / ".env")
from playwright.sync_api import sync_playwright

# ── Content ──────────────────────────────────────────────────────────────────

GITHUB_URL = "https://github.com/Your Brand-Official/SisterProject-Coder"

LINKEDIN_POST = """🚀 We just open-sourced SisterProject-Coder — because the community deserves a coder that doesn't get cut from the plan.

When Claude Code removed its coder from the Pro plan, thousands of developers were left without a powerful AI coding partner. We built SisterProject-Coder to fill that gap — and gave it to the community for free.

What makes SisterProject-Coder different:

🧠 Council of LLMs — Claude, GPT-4o, and Gemini vote on every major code decision. No single model blind spot.

🏠 Runs fully local — Ollama, vLLM, llama.cpp via MCP. Your code never leaves your machine if you want it that way.

⚡ Hybrid mode — local speed for routine tasks, cloud power for complex reasoning. Automatic routing.

🔒 Governed by default — every action has an audit trail. You can see exactly what the AI did and why.

Built on the same governed multi-agent architecture as SisterProject OS — but laser-focused on software development.

If you've been looking for an AI coding partner that works WITH your stack, not around it — this is it.

⭐ Star us on GitHub and join the community building the future of AI-assisted development.

🔗 {github_url}

#AI #OpenSource #SisterProjectCoder #LLM #Ollama #ClaudeCode #CodingAI #MASai #DeveloperTools #ArtificialIntelligence""".format(github_url=GITHUB_URL)

INSTAGRAM_CAPTION = """🚨 SisterProject-Coder just dropped on GitHub — FREE for the community.

Claude Code cut their coder from Pro? We built something better.

✅ Council of 3 LLMs deciding together
✅ Runs on Ollama / vLLM / llama.cpp (100% local)
✅ Hybrid: local speed + cloud power
✅ Full audit trail on every action

Link in bio 👆 or search: Your Brand-Official/SisterProject-Coder

#SisterProjectCoder #AI #OpenSource #Ollama #MASai #CodeWithAI #Developer #LLM"""

X_TWEET = """🚀 Introducing SisterProject-Coder — open source, free for the community.

Claude Code cut its coder from Pro. We built an alternative:
✅ Council of LLMs (Claude + GPT-4o + Gemini voting)
✅ Runs on @ollama / vLLM / llama.cpp
✅ Hybrid local+cloud mode
✅ Full audit trail

{github_url}

#AI #OpenSource #ClaudeCode #Ollama""".format(github_url=GITHUB_URL)

# ── Video ─────────────────────────────────────────────────────────────────────
VIDEO_PATH = ROOT / "data" / "renders" / "script_20" / "final.mp4"

# ── Credentials ───────────────────────────────────────────────────────────────
IG_USER  = os.environ.get("INSTAGRAM_USERNAME", "")
IG_PASS  = os.environ.get("INSTAGRAM_PASSWORD", "")
LI_USER  = os.environ.get("LINKEDIN_USERNAME", "you@example.com")
LI_PASS  = os.environ.get("LINKEDIN_PASSWORD", "")
TWAPI_KEY = os.environ.get("TWITTERAPI_IO_KEY", "")

BROWSER_PROFILES = ROOT / "browser-profiles"


def ts():
    return datetime.now().strftime("%H:%M:%S")


def log(msg):
    print(f"[{ts()}] {msg}", flush=True)


# ── TwitterAPI.io post ────────────────────────────────────────────────────────
def post_x_twitterapi():
    if not TWAPI_KEY:
        log("X: No TWITTERAPI_IO_KEY — skipping")
        return
    log("X: Posting via TwitterAPI.io...")
    try:
        resp = requests.post(
            "https://api.twitterapi.io/twitter/tweet/create",
            headers={"X-API-Key": TWAPI_KEY, "Content-Type": "application/json"},
            json={"text": X_TWEET},
            timeout=30,
        )
        data = resp.json()
        log(f"X: Response {resp.status_code}: {json.dumps(data)[:300]}")
        if resp.status_code == 200 and data.get("status") == "success":
            tweet_id = data.get("tweet", {}).get("id") or data.get("id")
            log(f"X: Posted! https://x.com/masai_tech/status/{tweet_id}")
            return data
        else:
            log(f"X: Failed — {data}")
    except Exception as e:
        log(f"X: Exception — {e}")


# ── LinkedIn headful post ─────────────────────────────────────────────────────
def post_linkedin_headful():
    log("LinkedIn: Opening headful browser...")
    profile_dir = BROWSER_PROFILES / "linkedin"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
            no_viewport=False,
            viewport={"width": 1280, "height": 800},
        )
        page = ctx.new_page()
        page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        # If login wall appears, try credentials or wait for user
        if page.locator('input#username').count() > 0:
            log("LinkedIn: Login required — using credentials...")
            if LI_PASS:
                page.fill('input#username', LI_USER)
                time.sleep(0.5)
                page.fill('input#password', LI_PASS)
                time.sleep(0.5)
                page.click('button[type="submit"]')
                page.wait_for_load_state("networkidle", timeout=30000)
                time.sleep(4)
            else:
                log("LinkedIn: No password in .env — please log in in the browser window (30s)...")
                time.sleep(30)

        # Dismiss any modals
        try:
            page.click('button[aria-label="Dismiss"]', timeout=2000)
        except Exception:
            pass

        # Start post
        log("LinkedIn: Clicking 'Start a post'...")
        try:
            page.click('button.share-box-feed-entry__trigger, button[aria-label="Start a post"]', timeout=10000)
        except Exception:
            try:
                page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded")
                time.sleep(2)
                page.click('button.share-box-feed-entry__trigger', timeout=8000)
            except Exception as e:
                log(f"LinkedIn: Could not find Start-a-post button: {e}")
                ctx.close()
                return

        time.sleep(1.5)

        # Type the post
        log("LinkedIn: Typing post content...")
        try:
            editor = page.locator('div.ql-editor[contenteditable="true"], div[data-placeholder="What do you want to talk about?"]').first
            editor.click()
            time.sleep(0.5)
            # Type line by line to avoid pasting issues
            for line in LINKEDIN_POST.split("\n"):
                page.keyboard.type(line, delay=15)
                page.keyboard.press("Shift+Enter")
            time.sleep(1)
        except Exception as e:
            log(f"LinkedIn: Editor error: {e}")
            ctx.close()
            return

        # Post
        log("LinkedIn: Clicking Post button...")
        try:
            page.click('button.share-actions__primary-action, button[aria-label="Post"]', timeout=10000)
            time.sleep(5)
            log("LinkedIn: POST SUBMITTED!")
        except Exception as e:
            log(f"LinkedIn: Post button not found: {e}")

        # Save session cookies
        ctx.storage_state(path=str(profile_dir / "session.json"))
        time.sleep(3)
        ctx.close()


# ── Instagram headful post ────────────────────────────────────────────────────
def post_instagram_headful():
    log("Instagram: Opening headful browser...")
    profile_dir = BROWSER_PROFILES / "instagram"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 430, "height": 932},
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
            ),
        )
        page = ctx.new_page()
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        # Auto-login if needed
        if page.locator('input[name="username"]').count() > 0:
            log(f"Instagram: Logging in as {IG_USER}...")
            page.fill('input[name="username"]', IG_USER)
            time.sleep(0.8)
            page.fill('input[name="password"]', IG_PASS)
            time.sleep(0.8)
            page.click('button[type="submit"]')
            page.wait_for_load_state("networkidle", timeout=30000)
            time.sleep(5)
            # Save info prompt
            try:
                page.click('button:has-text("Save info"), button:has-text("Not now")', timeout=4000)
            except Exception:
                pass
            time.sleep(2)

        log("Instagram: Navigating to create post...")
        # Try new post button
        try:
            page.click('svg[aria-label="New post"], a[href="/create/style/"]', timeout=8000)
        except Exception:
            page.goto("https://www.instagram.com/create/style/", wait_until="domcontentloaded")
        time.sleep(2)

        if VIDEO_PATH.exists():
            log(f"Instagram: Uploading {VIDEO_PATH.name} ({VIDEO_PATH.stat().st_size // 1024} KB)...")
            try:
                fi = page.locator('input[type="file"]')
                if fi.count() == 0:
                    page.click('button:has-text("Select from computer")', timeout=5000)
                    time.sleep(1)
                page.locator('input[type="file"]').first.set_input_files(str(VIDEO_PATH))
                time.sleep(6)
            except Exception as e:
                log(f"Instagram: File upload error: {e}")

        # Click through crop/trim/filter steps
        for step in range(3):
            try:
                page.click('div[role="button"]:has-text("Next")', timeout=5000)
                time.sleep(1.5)
            except Exception:
                break

        # Caption
        try:
            page.click('div[aria-label="Write a caption..."], textarea[aria-label="Write a caption..."]', timeout=8000)
            time.sleep(0.5)
            page.keyboard.type(INSTAGRAM_CAPTION, delay=10)
            time.sleep(1)
        except Exception as e:
            log(f"Instagram: Caption error: {e}")

        # Share
        try:
            page.click('div[role="button"]:has-text("Share")', timeout=10000)
            time.sleep(12)
            log("Instagram: POST SUBMITTED!")
        except Exception as e:
            log(f"Instagram: Share button error: {e}")

        ctx.storage_state(path=str(profile_dir / "session.json"))
        time.sleep(3)
        ctx.close()


if __name__ == "__main__":
    log("=" * 60)
    log("Your Brand ContentOps — Immediate post to LinkedIn + Instagram + X")
    log("=" * 60)

    # 1. Post to X via TwitterAPI.io (no browser needed)
    post_x_twitterapi()

    # 2. Post SisterProject Coder announcement to LinkedIn
    log("\n--- LINKEDIN ---")
    post_linkedin_headful()

    # 3. Post video to Instagram
    log("\n--- INSTAGRAM ---")
    post_instagram_headful()

    log("\n" + "=" * 60)
    log("Done. Check browser windows for any manual steps needed.")
    log("=" * 60)
