"""Persistent-session Playwright helpers - ContentOps Chrome + CDP.

Architecture:
  ContentOps runs its OWN dedicated Chrome instance (separate from the user's
  regular Chrome). This avoids the profile-lock conflict when the user's Chrome
  is already open. The dedicated Chrome lives at:

      browser-profiles/master/      ← persistent user-data dir
      port 9222 (CHROME_DEBUG_PORT) ← remote debugging port

  On first run: Chrome opens headful - log in to each platform tab once.
  Subsequent runs: CDP attaches silently; all sessions are already active.

  Posting flow:
    launch_contentops_chrome()   →  starts Chrome with CDP + opens platform tabs
    open_platform_tabs()         →  opens/refreshes all platform tabs in that Chrome
    ctx_for_cdp()                →  Playwright CDP connection for automation
    ctx_for(platform)            →  CDP preferred, Playwright Chromium fallback

Anti-bot measures (injected into every page):
  - navigator.webdriver → undefined
  - Canvas fingerprint noise (1-bit XOR on last byte of toDataURL output)
  - WebGL vendor/renderer spoofed to Intel Iris (generic, common in the wild)
  - Permissions API - report notifications as 'default' not 'denied'
  - Human-like sleep (2-6s between major actions)
  - Human-like typing (15-35ms per keystroke)

Environment:
  CHROME_DEBUG_PORT   CDP port (default: 9222)
  CHROME_EXE          path to chrome.exe if not at the default location
  CONTENTOPS_BROWSER_PROFILES  root for browser profile dirs (default: ../browser-profiles)
"""
from __future__ import annotations

import json
import logging
import os
import random
import subprocess
import time
from pathlib import Path
from typing import Literal, get_args

from playwright.sync_api import BrowserContext, sync_playwright

# 2026-06-02 — load .env so EVERY consumer of session.py (dashboard, cron tasks,
# publish_now, manual CLI) honors the same Chrome config — especially
# CONTENTOPS_USE_DEDICATED_CHROME=1 (the dedicated bot profile). Without this,
# only processes whose parent exported the var saw it; the dashboard/cron didn't,
# so they'd fall back to the real-profile path and fight the operator's Chrome.
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
except Exception:
    pass

log = logging.getLogger("contentops.social.session")

# ─── Paths ────────────────────────────────────────────────────────────────────
PROFILES_ROOT = Path(os.environ.get(
    "CONTENTOPS_BROWSER_PROFILES",
    str(Path(__file__).resolve().parents[2] / "browser-profiles"),
))
PROFILES_ROOT.mkdir(parents=True, exist_ok=True)

# Dedicated ContentOps Chrome profile (separate from user's real Chrome)
CONTENTOPS_PROFILE_DIR = PROFILES_ROOT / "master"
CONTENTOPS_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

# User's real Chrome (for profile discovery only - not used for automation)
CHROME_USER_DATA = Path(os.environ.get(
    "CHROME_USER_DATA_DIR",
    str(Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"),
))

CHROME_DEBUG_PORT = int(os.environ.get("CHROME_DEBUG_PORT", "9222"))
CHROME_EXE = os.environ.get(
    "CHROME_EXE",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)

# Platform set - Bluesky removed 2026-04-28 (operator decision: ICP concentration on
# X/LinkedIn/YouTube; Bluesky's reach for AI-startup content is too thin to justify the
# extra surface). Re-add by extending this Literal if X becomes hostile.
#
# Account ownership matrix (2026-05-14 corrected per operator):
#   ContentOps Chrome profile  -> you@example.com
#     (was you@example.com; Google rejects sign-in on that profile
#      under automated CDP control with "couldn't sign you in" error)
#   x, instagram, linkedin, threads, youtube  -> signed in inside the gmail profile
#   tiktok                                     -> sisterproject.ai.secretary (separate Google login)
# The browser-puppeteer reads cookies from browser-profiles/master so account selection
# is purely "which session was active when you signed in." Don't hardcode account names.
Platform = Literal["x", "instagram", "linkedin", "tiktok", "youtube-studio", "threads"]
ALL_PLATFORMS: tuple[str, ...] = get_args(Platform)

# Mobile Safari UA - more tolerant of unusual behavior than desktop UA
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
MOBILE_VIEWPORT = {"width": 430, "height": 932}

# ─── Stealth init script injected into every page ─────────────────────────────
_STEALTH_JS = """
// 1. Hide automation fingerprint
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3] });

// 2. Canvas fingerprint noise - XOR the last byte of every toDataURL output
(function() {
  const orig = HTMLCanvasElement.prototype.toDataURL;
  HTMLCanvasElement.prototype.toDataURL = function(...args) {
    const data = orig.apply(this, args);
    const c = data.charCodeAt(data.length - 1) ^ 1;
    return data.slice(0, -1) + String.fromCharCode(c);
  };
})();

// 3. WebGL vendor/renderer spoof (common laptop GPU, not headless SWIFTSHADER)
(function() {
  const patch = (proto) => {
    const orig = proto.getParameter;
    proto.getParameter = function(p) {
      if (p === 37445) return 'Intel Inc.';
      if (p === 37446) return 'Intel Iris OpenGL Engine';
      return orig.call(this, p);
    };
  };
  if (window.WebGLRenderingContext) patch(WebGLRenderingContext.prototype);
  if (window.WebGL2RenderingContext) patch(WebGL2RenderingContext.prototype);
})();

// 4. Permissions API - report notifications as 'default'
(function() {
  const q = navigator.permissions && navigator.permissions.query;
  if (q) {
    navigator.permissions.query = (p) =>
      p.name === 'notifications'
        ? Promise.resolve({ state: 'default' })
        : q.call(navigator.permissions, p);
  }
})();
"""


# ─── Chrome profile discovery (user's real Chrome - read-only metadata) ────────

def list_chrome_profiles() -> list[dict]:
    """Read Chrome's Local State and return all profiles with their display names.

    Returns list of: {dir_name, display_name, email, is_active}
    sorted so the currently active profile is first.
    """
    local_state = CHROME_USER_DATA / "Local State"
    if not local_state.exists():
        log.warning(f"Chrome Local State not found at {local_state}")
        return []
    try:
        data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
        info_cache = data.get("profile", {}).get("info_cache", {})
        last_used = data.get("profile", {}).get("last_used", "Default")
        out = []
        for dir_name, info in info_cache.items():
            out.append({
                "dir_name": dir_name,
                "display_name": info.get("name") or info.get("gaia_name") or dir_name,
                "email": info.get("user_name") or info.get("gaia_email") or "",
                "is_active": dir_name == last_used,
            })
        return sorted(out, key=lambda p: (not p["is_active"], p["display_name"].lower()))
    except Exception as e:
        log.warning(f"Could not parse Chrome Local State: {e}")
        return []


def find_chrome_profile_dir(display_name: str | None = None) -> str:
    """Return the Chrome profile folder name for the given display name.
    Falls back to the last-used (active) profile.
    """
    profiles = list_chrome_profiles()
    if not profiles:
        return "Default"
    if display_name:
        for p in profiles:
            if p["display_name"].lower() == display_name.lower():
                return p["dir_name"]
    for p in profiles:
        if p["is_active"]:
            return p["dir_name"]
    return profiles[0]["dir_name"]


# ─── CDP helpers ───────────────────────────────────────────────────────────────

def is_chrome_debug_running(port: int = CHROME_DEBUG_PORT) -> bool:
    """Return True if Chrome is already listening on the CDP debug port."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _find_chrome_exe() -> str | None:
    """Find chrome.exe on disk. Returns None if not found."""
    candidates = [
        CHROME_EXE,
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    return None


def launch_contentops_chrome(port: int = CHROME_DEBUG_PORT) -> bool:
    """Attach to whatever Chrome is on `port` -- preferring the operator's REAL Chrome.

    Architecture (changed 2026-04-28 per operator request):
      Old: spawn a dedicated Chrome at browser-profiles/master with debug port.
           Problem: the dedicated profile had no real history, so X / IG anti-bot
           flagged its automation, AND the operator was confused by two Chromes
           running side-by-side ("which one are you driving?").
      New: attach to whatever Chrome is on port 9222. Operator launches their real
           Chrome with debug port via scripts/launch-real-chrome-debug.ps1 (which
           closes Chrome + relaunches with `--remote-debugging-port=9222` using the
           default user-data-dir, so all sessions/bookmarks/extensions persist).

    Fallback: if the operator wants the old isolated-profile behavior (e.g. to
    avoid touching their main Chrome), set env CONTENTOPS_USE_DEDICATED_CHROME=1.
    """
    if is_chrome_debug_running(port):
        log.info(f"Attached to existing Chrome on port {port}")
        return True

    use_dedicated = os.environ.get("CONTENTOPS_USE_DEDICATED_CHROME", "0") == "1"
    if not use_dedicated:
        # 2026-05-29 (operator: "automatically open the SAME logged-in profile —
        # gmail + saved passwords"): instead of erroring, AUTO-LAUNCH the operator's
        # REAL Chrome profile with the debug port. This is the profile that's
        # already signed into gmail + every platform (passwords saved). Defaults
        # match the live setup (User Data / Profile 1); override via env.
        # NOTE: Chrome dedups by user-data-dir — if a NON-debug Chrome is already
        # open on this profile, the new launch just opens a tab in it and the port
        # won't bind; we detect that and fall back to the manual-relaunch hint.
        exe = _find_chrome_exe()
        if exe:
            user_data = os.environ.get("CHROME_USER_DATA_DIR", str(CHROME_USER_DATA))
            profile = os.environ.get("CHROME_PROFILE_DIR", "Profile 1")
            log.info(f"Auto-launching real Chrome (profile {profile!r}) with debug port {port}")
            cmd = [
                exe,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={user_data}",
                f"--profile-directory={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-blink-features=AutomationControlled",
                "--disable-features=Translate",
            ]
            try:
                subprocess.Popen(
                    cmd,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    close_fds=True,
                )
                for _ in range(20):  # up to 10s for the port to come up
                    time.sleep(0.5)
                    if is_chrome_debug_running(port):
                        log.info(f"Auto-launched Chrome on port {port} (profile {profile!r}, logged in)")
                        return True
            except Exception as e:
                log.warning(f"Auto-launch of real Chrome failed: {e}")
        log.error(
            f"No Chrome on port {port} and auto-launch couldn't bind it — your "
            f"normal Chrome is likely already open on this profile (Chrome locks the "
            f"user-data-dir). Close Chrome, or run:\n"
            f"  cd .\n  .\\scripts\\launch-real-chrome-debug.ps1\n"
            f"(Or set CONTENTOPS_USE_DEDICATED_CHROME=1 to spawn an isolated profile.)"
        )
        return False

    # Fallback path -- spawn the dedicated profile (legacy behavior)
    exe = _find_chrome_exe()
    if not exe:
        log.error("chrome.exe not found -- set CHROME_EXE in .env")
        return False

    log.warning(
        f"CONTENTOPS_USE_DEDICATED_CHROME=1 -- spawning isolated Chrome at "
        f"{CONTENTOPS_PROFILE_DIR}. This profile has no real browsing history "
        f"so anti-automation systems may flag posts. Recommended: use the launcher script."
    )
    # 2026-06-02: launch OFF-SCREEN so the bot Chrome renders normally (real
    # paint = anti-bot safe) but never appears on the operator's desktop or
    # steals focus. -32000,-32000 is off any monitor; combined with the
    # bring_to_front() no-op (cdp_driver), the window does the posting job
    # silently in the background. Set CONTENTOPS_FOREGROUND_POST=1 to launch
    # on-screen for debugging.
    _bg = os.environ.get("CONTENTOPS_FOREGROUND_POST", "0") != "1"
    pos = "--window-position=-32000,-32000" if _bg else "--window-position=100,50"
    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={CONTENTOPS_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=Translate,CalculateNativeWinOcclusion",
        "--window-size=1280,800",
        pos,
    ]

    try:
        subprocess.Popen(
            cmd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
        for _ in range(16):  # up to 8s
            time.sleep(0.5)
            if is_chrome_debug_running(port):
                log.info(f"Dedicated Chrome launched -- port {port}, profile {CONTENTOPS_PROFILE_DIR}")
                return True
        log.warning(f"Dedicated Chrome started but CDP port {port} not responding within 8s")
        return False
    except Exception as e:
        log.error(f"Failed to launch dedicated Chrome: {e}")
        return False


# ─── SAFE dedicated-Chrome lifecycle (NEVER touches the operator's Chrome) ──────
# 2026-06-03 (operator HARD rule: "never close the chromes I'm using — only launch
# and control your OWN one, and be responsible for that one"). Every kill below
# filters chrome.exe by the DEDICATED user-data-dir (browser-profiles/master) in its
# command line. The operator's everyday Chrome has a DIFFERENT user-data-dir, so it
# can NEVER match → it can never be closed by the bot. This is the ONLY kill path
# the bot uses; blanket `Get-Process chrome | kill` and the real-profile launcher are
# retired from every automated path.

def kill_dedicated_chrome() -> int:
    """Force-kill ONLY the bot's dedicated Chrome (browser-profiles/master) + its
    child renderers, matched by the dedicated user-data-dir in each process command
    line. Returns the count targeted. NEVER touches a Chrome with a different
    user-data-dir (i.e. the operator's everyday Chrome)."""
    marker = str(CONTENTOPS_PROFILE_DIR).replace("'", "''")  # PS single-quote escape
    ps = (
        "$m = '" + marker + "'; "
        "$p = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($m) }; "
        "$n = ($p | Measure-Object).Count; "
        "foreach ($x in $p) { & taskkill.exe /F /T /PID $x.ProcessId 2>$null | Out-Null }; "
        "Write-Output $n"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        n = int((r.stdout or "0").strip() or 0)
        log.info(f"kill_dedicated_chrome: terminated {n} dedicated proc(s) "
                 f"(matched dedicated user-data-dir); operator Chrome untouched")
        return n
    except Exception as e:
        log.warning(f"kill_dedicated_chrome failed: {type(e).__name__}: {e}")
        return 0


def restart_dedicated_chrome(port: int = CHROME_DEBUG_PORT) -> bool:
    """Kill ONLY the dedicated Chrome, wait for the debug port to free, relaunch it
    fresh off-screen. Safe wedge/health recovery — the operator's Chrome is never hit."""
    kill_dedicated_chrome()
    for _ in range(16):  # up to 8s for the debug port to free
        if not is_chrome_debug_running(port):
            break
        time.sleep(0.5)
    return launch_contentops_chrome(port)


def prune_chrome_tabs(keep: int = 1, port: int = CHROME_DEBUG_PORT) -> int:
    """Close stray tabs in the bot's dedicated Chrome, keeping at most `keep` (prefers a
    blank/newtab). Run before AND after a posting batch so tabs NEVER accumulate round
    over round (operator: 'you used to post one by one and close, not leave 10 tabs').
    Returns the number closed. Best-effort, never raises."""
    import json as _json
    import urllib.request
    try:
        tabs = _json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=6).read())
        pages = [t for t in tabs if t.get("type") == "page"]
        if len(pages) <= keep:
            return 0
        blank = next((t for t in pages if "newtab" in (t.get("url") or "") or t.get("url") == "about:blank"), None)
        keepers = {(blank or pages[0])["id"]}
        closed = 0
        for t in pages:
            if t["id"] in keepers:
                continue
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{t['id']}", timeout=5).read()
                closed += 1
            except Exception:
                pass
        if closed:
            log.info(f"prune_chrome_tabs: closed {closed} stray tab(s), kept {len(keepers)}")
        return closed
    except Exception as e:
        log.warning(f"prune_chrome_tabs failed: {type(e).__name__}: {e}")
        return 0


def ensure_healthy_dedicated_chrome(port: int = CHROME_DEBUG_PORT, max_tabs: int = 8) -> bool:
    """Guarantee a HEALTHY dedicated Chrome before a posting batch: up + CDP-responsive +
    NOT tab-bloated. PRUNES leftover tabs (clean slate, keep 1) instead of accumulating;
    only RESTARTS (dedicated-only) if Chrome is genuinely unresponsive/wedged. Never
    touches the operator's everyday Chrome. No-op when not in dedicated mode."""
    if os.environ.get("CONTENTOPS_USE_DEDICATED_CHROME", "0") != "1":
        return is_chrome_debug_running(port)
    if not is_chrome_debug_running(port):
        return launch_contentops_chrome(port)
    try:
        import urllib.request
        import json as _json
        raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=6).read()
        pages = [t for t in _json.loads(raw) if t.get("type") == "page"]
        if len(pages) > 1:
            prune_chrome_tabs(keep=1, port=port)   # clean slate, no accumulation
        return True
    except Exception:
        log.info("dedicated chrome unresponsive to /json/list — restarting (dedicated-only)")
        return restart_dedicated_chrome(port)


def view_bot_chrome(cmd: str = "status", port: int = CHROME_DEBUG_PORT) -> dict:
    """Show (bring on-screen) / hide (minimize) the bot's dedicated Chrome window so the
    operator can WATCH it work, then send it back. Uses CDP Browser.setWindowBounds — no
    relaunch, the logged-in session is untouched. cmd in {show, hide, status}.

    2026-06-03 (operator): the bot Chrome runs off-screen so it never interrupts; this
    lets the operator peek at a live post/cleanup on demand (script + dashboard button).
    """
    import json as _json
    import urllib.request
    try:
        from websockets.sync.client import connect
        ver = _json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=6).read())
        tabs = _json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=6).read())
        page = next((t for t in tabs if t.get("type") == "page"), None)
        if not page:
            return {"ok": False, "error": "bot Chrome has no page target (is it running?)"}
        ws = connect(ver["webSocketDebuggerUrl"], max_size=8 * 1024 * 1024, open_timeout=10)
        _mid = [0]

        def _s(method, params=None):
            _mid[0] += 1
            ws.send(_json.dumps({"id": _mid[0], "method": method, "params": params or {}}))
            while True:
                r = _json.loads(ws.recv(timeout=10))
                if r.get("id") == _mid[0]:
                    return r.get("result", {})

        try:
            wid = _s("Browser.getWindowForTarget", {"targetId": page["id"]}).get("windowId")
            if wid is None:
                return {"ok": False, "error": "could not resolve windowId"}
            if cmd == "show":
                _s("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
                _s("Browser.setWindowBounds", {"windowId": wid, "bounds": {
                    "left": 80, "top": 60, "width": 1320, "height": 860, "windowState": "normal"}})
                return {"ok": True, "state": "on-screen"}
            if cmd == "hide":
                _s("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
                return {"ok": True, "state": "minimized"}
            return {"ok": True, "bounds": _s("Browser.getWindowForTarget", {"targetId": page["id"]}).get("bounds", {})}
        finally:
            ws.close()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def launch_chrome_with_profile(
    profile_dir_name: str = "Default",
    port: int = CHROME_DEBUG_PORT,
    headless: bool = False,
) -> bool:
    """Launch the user's real Chrome with a specific profile and remote debugging.

    NOTE: This will fail if the user's Chrome is already running with the same
    profile, because Chrome locks the user-data-dir. Use launch_contentops_chrome()
    for automation - it uses a separate profile that never conflicts.

    profile_dir_name: folder inside User Data (e.g. 'Default', 'Profile 1').
    Returns True when Chrome's debug port is responsive.
    """
    if is_chrome_debug_running(port):
        log.info(f"Chrome debug port {port} already open - reusing existing session")
        return True

    exe = _find_chrome_exe()
    if not exe:
        log.error("chrome.exe not found - set CHROME_EXE in .env")
        return False

    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--profile-directory={profile_dir_name}",
        f"--user-data-dir={CHROME_USER_DATA}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--disable-blink-features=AutomationControlled",
    ]
    if headless:
        cmd.append("--headless=new")

    try:
        subprocess.Popen(
            cmd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
        for _ in range(12):
            time.sleep(0.5)
            if is_chrome_debug_running(port):
                log.info(f"Chrome launched - profile '{profile_dir_name}', port {port}")
                return True
        log.warning(f"Chrome started but debug port {port} not responding within 6s")
        return False
    except Exception as e:
        log.error(f"Failed to launch Chrome: {e}")
        return False


# ─── Context manager ───────────────────────────────────────────────────────────

class _ManagedContext:
    """Wraps (Playwright, BrowserContext). Closes cleanly; CDP mode leaves Chrome running."""
    __slots__ = ("pw", "ctx", "_is_cdp")

    def __init__(self, pw, ctx: BrowserContext, is_cdp: bool = False):
        self.pw, self.ctx, self._is_cdp = pw, ctx, is_cdp

    def __enter__(self) -> BrowserContext:
        return self.ctx

    def __exit__(self, *a) -> None:
        try:
            if not self._is_cdp:
                self.ctx.close()
        finally:
            self.pw.stop()


def _apply_stealth(ctx: BrowserContext) -> None:
    ctx.add_init_script(_STEALTH_JS)


# ─── Public API ───────────────────────────────────────────────────────────────

def ctx_for_cdp(port: int = CHROME_DEBUG_PORT) -> _ManagedContext:
    """Connect Playwright to an already-running Chrome via CDP.
    Chrome must have been started with --remote-debugging-port=<port>.
    """
    pw = sync_playwright().start()
    try:
        # 2026-05-14 -- bumped from 30s to 90s. Operator's Chrome runs with
        # 15-25 tabs (Klaviyo, LinkedIn, Stripe iframes, recaptcha widgets,
        # Threads, X, YouTube Studio, Instagram). Playwright's CDP attach
        # enumerates all targets after the websocket handshake; that scan
        # can take 30-60s on a loaded browser. 90s tolerates it without
        # masking a truly broken Chrome.
        browser = pw.chromium.connect_over_cdp(
            f"http://127.0.0.1:{port}",
            timeout=90_000,
        )
    except Exception:
        pw.stop()  # free the event loop so fallback sync_playwright() can start
        raise
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    _apply_stealth(ctx)
    return _ManagedContext(pw, ctx, is_cdp=True)


def profile_dir(platform: Platform) -> Path:
    """Per-platform Playwright fallback profile dir (used when CDP is unavailable)."""
    p = PROFILES_ROOT / platform
    p.mkdir(parents=True, exist_ok=True)
    return p


# Platform → URL substrings that identify an "open tab for this platform."
# We match by SUBSTRING (not exact equality) because tabs may sit on /home,
# /notifications, /<handle>, /messages, etc. - all of them count as "the X tab."
_PLATFORM_URL_HINTS: dict[str, tuple[str, ...]] = {
    "x":              ("x.com",  "twitter.com"),
    "instagram":      ("instagram.com",),
    "linkedin":       ("linkedin.com",),
    "tiktok":         ("tiktok.com",),
    "youtube-studio": ("studio.youtube.com",),
    "youtube":        ("studio.youtube.com", "youtube.com"),
    "threads":        ("threads.net", "threads.com"),
}


def page_for_platform(ctx: BrowserContext, platform: str, fallback_url: str | None = None):
    """Return a page (tab) bound to this platform - REUSING an open tab if one exists.

    Why: the operator already has X / IG / LI / TT / YT / Threads tabs open and
    signed in. Calling ctx.new_page() spawns a fresh tab on every post → tab
    sprawl, cookie-jar racing, and the operator can't tell what's happening.
    Instead we walk ctx.pages, find the first tab whose URL contains a hint
    for this platform, bring it to front, and reuse it. Fresh tab only as
    last resort.

    Returns: playwright.sync_api.Page - already navigated to fallback_url
             (or left on its current URL if reusing a tab on the platform).
    """
    hints = _PLATFORM_URL_HINTS.get(platform, ())
    chosen = None
    for pg in ctx.pages:
        try:
            url = pg.url or ""
        except Exception:
            continue
        if any(h in url for h in hints):
            chosen = pg
            break
    if chosen is None:
        log.info(f"no existing tab for {platform} -> opening new tab")
        chosen = ctx.new_page()
        if fallback_url:
            chosen.goto(fallback_url, wait_until="domcontentloaded", timeout=30000)
    else:
        log.info(f"reusing existing {platform} tab: {chosen.url[:80]}")
        try:
            chosen.bring_to_front()
        except Exception:
            pass
    return chosen


def ctx_for(platform: Platform, headless: bool = True) -> _ManagedContext:
    """Return a browser context for this platform.

    Attaches to the operator's already-running ContentOps Chrome via CDP.
    Retries on transient timeouts (Playwright sometimes can't complete the
    websocket handshake on the first try if Chrome is busy or a prior
    debugger session left state). After RETRIES exhausted, RAISES instead
    of launching a fresh Chromium - a fresh browser would have no logged-in
    cookies and the puppeteer would try Google-OAuth sign-in mid-post,
    which is the exact bug operator caught 2026-05-12.

    To enable: run `contentops.bat` which launches Chrome with the right
    user-data-dir + --remote-debugging-port=9222 and signs in once.
    """
    RETRIES = 3
    RETRY_GAP_S = 2.0
    if not is_chrome_debug_running(CHROME_DEBUG_PORT):
        raise RuntimeError(
            f"ContentOps Chrome (CDP :{CHROME_DEBUG_PORT}) is not running. "
            f"Double-click contentops.bat to start it; it opens Chrome with "
            f"--remote-debugging-port=9222 + your profile 'you@example.com'. "
            f"Refusing to fall back to a fresh Chromium because that browser has "
            f"no logged-in cookies and would try to sign in via Google OAuth "
            f"mid-post (the bug fix from 2026-05-12)."
        )
    last_err: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            log.info(f"CDP attach attempt {attempt}/{RETRIES} for {platform}")
            return ctx_for_cdp(CHROME_DEBUG_PORT)
        except Exception as e:
            last_err = e
            log.warning(f"CDP attempt {attempt} failed ({type(e).__name__}: {e}) - "
                        f"retrying in {RETRY_GAP_S}s" if attempt < RETRIES
                        else f"CDP attempt {attempt} failed; no more retries")
            if attempt < RETRIES:
                time.sleep(RETRY_GAP_S)
    raise RuntimeError(
        f"All {RETRIES} CDP attach attempts to :{CHROME_DEBUG_PORT} failed. "
        f"Last error: {type(last_err).__name__}: {last_err}. "
        f"Verify CDP at http://127.0.0.1:{CHROME_DEBUG_PORT}/json/version. "
        f"If Chrome is up but CDP hangs, close all Chrome windows and re-run "
        f"contentops.bat - a stale debugger session is the usual cause."
    ) from last_err


# ─── Timing helpers ────────────────────────────────────────────────────────────

def human_sleep(base_s: float = 2.0, jitter_s: float = 4.0) -> None:
    time.sleep(base_s + random.random() * jitter_s)


def human_type(page, selector: str, text: str,
               delay_min_ms: int = 15, delay_max_ms: int = 35) -> None:
    page.click(selector)
    for ch in text:
        page.keyboard.type(ch, delay=delay_min_ms + random.random() * (delay_max_ms - delay_min_ms))


# ─── Login detection ───────────────────────────────────────────────────────────

def _home_url(platform: Platform) -> str:
    return {
        "x":              "https://x.com/home",
        "instagram":      "https://www.instagram.com/",
        "linkedin":       "https://www.linkedin.com/feed/",
        "tiktok":         "https://www.tiktok.com/foryou",
        "youtube-studio": "https://studio.youtube.com/",
        "threads":        "https://www.threads.net/",
        "bluesky":        "https://bsky.app/",
    }[platform]


def is_logged_in(page, platform: Platform) -> bool:
    """Heuristic - check for logged-in DOM markers. Returns False on login forms."""
    try:
        page.goto(_home_url(platform), wait_until="domcontentloaded", timeout=20000)
        human_sleep(1, 1.5)
    except Exception:
        return False
    if platform == "x":
        return (page.locator('[data-testid="primaryColumn"]').count() > 0
                and page.locator('[data-testid="loginButton"]').count() == 0)
    if platform == "instagram":
        return page.locator('svg[aria-label="Home"]').count() > 0
    if platform == "linkedin":
        return "feed" in page.url or page.locator('button[aria-label*="compose"]').count() > 0
    if platform == "tiktok":
        # 2026-06-02: feed-container check was timing-flaky (For-You list loads
        # late). Logged-OUT = on /login; otherwise accept profile/upload markers
        # which appear in the nav as soon as the shell loads.
        u = page.url
        if "/login" in u or "/signup" in u:
            return False
        return (page.locator('[data-e2e="recommend-list-item-container"]').count() > 0
                or page.locator('[data-e2e="profile-icon"], [data-e2e="nav-profile"], '
                                '[data-e2e="upload-icon"], a[href*="/upload"]').count() > 0)
    if platform == "youtube-studio":
        # 2026-06-02: robust detection. The old "channel/ in url" check false-
        # negatived because studio.youtube.com/ redirects to /channel/<id> only
        # AFTER load, and wait_until=domcontentloaded captured the URL too early.
        # New rule: logged-OUT = redirected to a Google sign-in; otherwise if we
        # landed on studio.youtube.com with any Studio shell element, we're in.
        u = page.url
        if "accounts.google.com" in u or "ServiceLogin" in u or "/signin" in u:
            return False
        return ("studio.youtube.com" in u or "channel/" in u
                or page.locator(
                    'ytcp-button#create-icon, #avatar-btn, '
                    'tp-yt-paper-icon-button#avatar-btn, ytcp-navigation-drawer, '
                    '#create-icon, [aria-label="Create"]'
                ).count() > 0)
    if platform == "threads":
        return page.locator('svg[aria-label="Create"]').count() > 0
    if platform == "bluesky":
        return page.locator('a[aria-label="Compose"]').count() > 0
    return False


# ─── Multi-platform tab management ─────────────────────────────────────────────

def open_platform_tabs(
    platforms: list[str] | None = None,
    port: int = CHROME_DEBUG_PORT,
    auto_launch: bool = True,
) -> dict[str, str]:
    """Open each platform in its own tab in the ContentOps Chrome window.

    If Chrome is not running and auto_launch=True, launches it automatically.
    Returns {platform: "logged_in" | "tab_opened" | "error: ..."}.

    Chrome stays open with all tabs after this returns - Playwright only
    disconnects; it does NOT close Chrome.
    """
    if platforms is None:
        platforms = list(ALL_PLATFORMS)

    if not is_chrome_debug_running(port):
        if not auto_launch:
            return {p: "error: Chrome not running" for p in platforms}
        log.info("ContentOps Chrome not running - launching now")
        if not launch_contentops_chrome(port):
            return {p: "error: Chrome failed to launch" for p in platforms}
        # Give Chrome a moment to fully initialize before opening tabs
        time.sleep(1.5)

    results: dict[str, str] = {}
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        _apply_stealth(ctx)

        for platform in platforms:
            url = _home_url(platform)
            try:
                page = ctx.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                human_sleep(0.8, 1.2)
                logged = is_logged_in(page, platform)
                results[platform] = "logged_in" if logged else "tab_opened"
                log.info(f"{platform}: {'logged_in' if logged else 'tab opened - sign in needed'}")
            except Exception as e:
                log.warning(f"{platform}: tab open failed - {e}")
                results[platform] = f"error: {e}"
    except Exception as e:
        log.error(f"CDP connect failed: {e}")
        return {p: f"error: CDP: {e}" for p in platforms}
    finally:
        pw.stop()  # disconnects Playwright, Chrome stays running with all tabs

    return results


def check_platform_logins(
    platforms: list[str] | None = None,
    port: int = CHROME_DEBUG_PORT,
) -> dict[str, str]:
    """Check login status for each platform via CDP (non-destructive - just checks current tabs).

    Returns {platform: "logged_in" | "not_logged_in" | "error: ..." | "chrome_offline"}.
    """
    if platforms is None:
        platforms = list(ALL_PLATFORMS)

    if not is_chrome_debug_running(port):
        return {p: "chrome_offline" for p in platforms}

    results: dict[str, str] = {}
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        _apply_stealth(ctx)

        for platform in platforms:
            try:
                page = ctx.new_page()
                logged = is_logged_in(page, platform)
                results[platform] = "logged_in" if logged else "not_logged_in"
                page.close()
            except Exception as e:
                results[platform] = f"error: {e}"
    except Exception as e:
        return {p: f"error: CDP: {e}" for p in platforms}
    finally:
        pw.stop()

    return results


def run_interactive_login(platform: Platform,
                          chrome_profile: str | None = None) -> bool:
    """LEGACY: Open a headful browser so the operator can sign in.

    Prefer open_platform_tabs() which opens all platforms at once in the
    ContentOps Chrome window.

    Returns True when a logged-in session is detected (up to 10 min wait).
    """
    log.info(f"Interactive login for {platform}")

    # Try ContentOps Chrome first (preferred)
    if launch_contentops_chrome(CHROME_DEBUG_PORT):
        try:
            with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
                page = ctx.new_page()
                page.goto(_home_url(platform), wait_until="domcontentloaded", timeout=60000)
                for _ in range(120):
                    try:
                        if is_logged_in(page, platform):
                            log.info(f"{platform}: login detected in ContentOps Chrome")
                            return True
                    except Exception:
                        pass
                    time.sleep(5)
        except Exception as e:
            log.warning(f"CDP login check failed: {e}")

    log.warning(f"{platform}: login not detected after 10 min")
    return False


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    plats = list(ALL_PLATFORMS) if len(sys.argv) < 2 else list(sys.argv[1:])
    print(f"Opening tabs for: {plats}")
    results = open_platform_tabs(plats)
    for p, s in results.items():
        print(f"  {p}: {s}")
    sys.exit(0 if all("error" not in v for v in results.values()) else 1)
