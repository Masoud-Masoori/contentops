"""ContentOps dashboard — FastAPI server on :4008.

Run with:
    .venv\\Scripts\\python.exe -m uvicorn contentops.dashboard.server:app --host 127.0.0.1 --port 4008

Or via: contentops.bat
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Body
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .. import browser_publisher, db, influencers, production_queue, viral
# 2026-05-30 cleanup: contentops.orchestrator + contentops.scripts (generate_for_niche)
# were deleted; the linear orchestrator chain (script→render→post inside one process)
# was replaced by the cron driver (contentops.motion_diagram_daily) + the agentic
# loop (contentops.agentic.loop) which both stage renders for human approval.
# Endpoint status after that cleanup (2026-06-05 corrected — the old note here
# wrongly called /api/runs + /api/run-pipeline dead):
#   /api/runs         LIVE  — reads data/motion_diagram_daily_log.jsonl
#   /api/run-pipeline LIVE  — spawns one agentic OODA cycle (--dispatch)
#   /api/script       410   — deprecated; author scripts via the make_* pipelines
#   /api/publish      410   — Postiz removed; use /api/browser-post instead
from ..llm import health as llm_health
from ..scraper import delete_niche, load_niches, scrape_niche, update_niche_settings
from ..signals import score_niche
from .. import scheduler as sched_module    # APScheduler daemon
from ..scrapers import SCRAPER_REGISTRY, available_types
from ..social.session import (
    list_chrome_profiles, find_chrome_profile_dir,
    launch_chrome_with_profile, launch_contentops_chrome,
    is_chrome_debug_running, is_logged_in, ctx_for,
    open_platform_tabs, check_platform_logins,
    ALL_PLATFORMS, CHROME_DEBUG_PORT, Platform as SocialPlatform,
)


def _wire_post_startup_logging() -> None:
    """Per 2026-04-28 Gemini council insight: pythonw.exe swallows stdout/stderr,
    so any post-startup exception (after uvicorn imports finish) writes to nowhere.

    Adding a RotatingFileHandler INSIDE the lifespan startup ensures it survives
    uvicorn's own logging.config.dictConfig (which runs at import time and would
    override a top-level logging.basicConfig). Once this fires, every Python log
    call from any contentops module persists to logs/contentops-runtime.log even
    when running under pythonw.exe. Critical for diagnosing the "0-byte err.log"
    failure mode that hid problems for months.
    """
    import logging
    import os
    from logging.handlers import RotatingFileHandler

    log_dir = Path(__file__).resolve().parents[2] / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except Exception as ex:
        print(f"[dashboard] cannot create logs dir ({type(ex).__name__}: {ex}); "
              "file logging disabled — startup continues.", flush=True)
        return

    # 2026-06-05 — a diagnostic logger must NEVER be load-bearing for startup.
    # A Codex-sandbox writer stamped a restrictive ACL on contentops-runtime.log
    # (BUILTIN\\Users left with ReadAndExecute only), so RotatingFileHandler's
    # append-open raised PermissionError [Errno 13] INSIDE the lifespan ->
    # uvicorn aborted ("Application startup failed. Exiting.") and :4008 stayed
    # dead for days. Now we try the canonical file, fall back to a PID-suffixed
    # file (always writable by the current user), then degrade to console-only.
    # The logging helper can no longer kill the server it was meant to diagnose.
    handler = None
    for path in (log_dir / "contentops-runtime.log",
                 log_dir / "contentops-runtime.local.log",   # stable, user-owned fallback (no per-PID litter)
                 log_dir / f"contentops-runtime.{os.getpid()}.log"):
        try:
            handler = RotatingFileHandler(
                path,
                maxBytes=5 * 1024 * 1024,  # 5 MB per file
                backupCount=3,             # keep 3 rotations -> 20 MB cap
                encoding="utf-8",
            )
            break
        except Exception as ex:
            print(f"[dashboard] log file {path.name} not writable "
                  f"({type(ex).__name__}: {ex}); trying fallback.", flush=True)
            handler = None
    if handler is None:
        print("[dashboard] file logging disabled (no writable log path); "
              "console logging only. Startup continues.", flush=True)
        return

    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s [%(process)d:%(threadName)s] %(message)s"
    ))
    handler.setLevel(logging.INFO)

    # Attach to the root logger AND uvicorn's own loggers (uvicorn doesn't propagate
    # to root by default, so we have to attach explicitly per logger).
    for name in ("", "contentops", "uvicorn", "uvicorn.error", "uvicorn.access", "apscheduler"):
        lg = logging.getLogger(name)
        # Avoid duplicate handlers on hot-reload
        if not any(getattr(h, "baseFilename", None) == handler.baseFilename for h in lg.handlers):
            lg.addHandler(handler)
        if lg.level > logging.INFO or lg.level == logging.NOTSET:
            lg.setLevel(logging.INFO)

    logging.getLogger("contentops").info(
        f"post-startup logging wired -> logs/{Path(handler.baseFilename).name}")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Start background scheduler on dashboard boot, tear down on shutdown.

    Reads data/settings.json on startup — if scraping was paused before the last
    shutdown, all jobs are paused immediately after the scheduler starts.
    """
    _wire_post_startup_logging()  # <-- 2026-04-28 council insight, see helper above
    sched = sched_module.init_scheduler()
    # Restore pause state from previous session
    try:
        settings = json.loads((Path(__file__).resolve().parents[2] / "data" / "settings.json")
                              .read_text(encoding="utf-8"))
        if settings.get("scraping_paused"):
            for job in sched.get_jobs():
                try:
                    job.pause()
                except Exception:
                    pass
    except Exception:
        pass  # no settings.json yet — fine, default to running
    try:
        yield
    finally:
        sched_module.shutdown_scheduler()


app = FastAPI(title="ContentOps Dashboard", version="0.3.0", lifespan=_lifespan)

ROOT = Path(__file__).resolve().parents[2]
RENDERS_DIR = ROOT / "data" / "renders"
RENDERS_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
_SETTINGS_PATH = DATA_DIR / "settings.json"

# Serve rendered MP4 + production artifacts directly so the UI can embed <video> tags.
app.mount("/renders", StaticFiles(directory=str(RENDERS_DIR)), name="renders")

# diagram_explainer / make_diagram_video.py renders land in outputs/diagrams/<slug>/,
# OUTSIDE data/renders. Mount it too so the renders gallery can show the infographic lane.
DIAGRAMS_DIR = ROOT / "outputs" / "diagrams"
DIAGRAMS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/diagrams", StaticFiles(directory=str(DIAGRAMS_DIR)), name="diagrams")


def _load_settings() -> dict[str, Any]:
    """Load persistent dashboard settings from data/settings.json."""
    try:
        return json.loads(_SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"scraping_paused": False}


def _save_setting(key: str, value: Any) -> None:
    s = _load_settings()
    s[key] = value
    _SETTINGS_PATH.write_text(json.dumps(s, indent=2), encoding="utf-8")


def _script_video_url(script_id: int) -> str | None:
    """Return /renders/script_<id>/final.mp4 URL if the file exists, else None."""
    p = RENDERS_DIR / f"script_{script_id}" / "final.mp4"
    return f"/renders/script_{script_id}/final.mp4" if p.exists() else None


def _script_render_artifacts(script_id: int) -> list[dict[str, Any]]:
    """Return a list of artifact files (narration.wav, beat_map.md, scene_prompts.md, etc.)
    present in data/renders/script_<id>/. Used to show production progress even before final.mp4 exists."""
    d = RENDERS_DIR / f"script_{script_id}"
    if not d.exists():
        return []
    return sorted(
        [
            {
                "name": f.name,
                "url": f"/renders/script_{script_id}/{f.name}",
                "size": f.stat().st_size,
            }
            for f in d.iterdir()
            if f.is_file() and f.name != "final.mp4"
        ],
        key=lambda x: x["name"],
    )


# --- API endpoints -----------------------------------------------------

@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "llm": llm_health(),
        "browser_ready": is_chrome_debug_running(CHROME_DEBUG_PORT),
        "niches": list(load_niches().keys()),
        "scheduler_running": sched_module.status()["running"],
    }


# ────────────────── Chrome profile + CDP login API ──────────────────────────

@app.get("/api/chrome/profiles")
def api_chrome_profiles() -> list[dict[str, Any]]:
    """List all Chrome profiles available on this machine."""
    return list_chrome_profiles()


@app.post("/api/chrome/launch")
async def api_chrome_launch(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Launch the ContentOps Chrome window (dedicated profile, CDP enabled).
    The ContentOps Chrome lives at browser-profiles/master/ — completely separate
    from the user's regular Chrome so both can run simultaneously.
    """
    ok = await run_in_threadpool(launch_contentops_chrome, CHROME_DEBUG_PORT)
    return {
        "ok": ok,
        "cdp_port": CHROME_DEBUG_PORT,
        "connected": is_chrome_debug_running(CHROME_DEBUG_PORT),
        "message": "ContentOps Chrome launched" if ok else "Chrome launch failed — check CHROME_EXE in .env",
    }


@app.get("/api/chrome/status")
def api_chrome_status() -> dict[str, Any]:
    """Check if ContentOps Chrome (CDP) is running."""
    return {
        "connected": is_chrome_debug_running(CHROME_DEBUG_PORT),
        "port": CHROME_DEBUG_PORT,
    }


@app.post("/api/chrome/view/{cmd}")
async def api_chrome_view(cmd: str) -> dict[str, Any]:
    """Show (bring on-screen) / hide (minimize) the bot's dedicated Chrome so the
    operator can watch it work, then send it back. cmd in {show, hide, status}."""
    if cmd not in ("show", "hide", "status"):
        raise HTTPException(status_code=400, detail="cmd must be show|hide|status")
    from contentops.social.session import view_bot_chrome
    return await run_in_threadpool(view_bot_chrome, cmd, CHROME_DEBUG_PORT)


@app.post("/api/chrome/open-tabs")
async def api_chrome_open_tabs(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Launch ContentOps Chrome (if needed) and open all platform tabs at once.
    Body (optional): {platforms: ["x","instagram",...]}  — defaults to all 7.
    Returns per-platform status: logged_in | tab_opened | error.
    """
    platforms = body.get("platforms", list(ALL_PLATFORMS))
    results = await run_in_threadpool(open_platform_tabs, platforms, CHROME_DEBUG_PORT, True)
    logged_in = [p for p, s in results.items() if s == "logged_in"]
    needs_login = [p for p, s in results.items() if s == "tab_opened"]
    errors = [p for p, s in results.items() if "error" in s]
    return {
        "ok": not errors or bool(logged_in or needs_login),
        "results": results,
        "logged_in": logged_in,
        "needs_login": needs_login,
        "errors": errors,
    }


@app.post("/api/chrome/check-logins")
async def api_chrome_check_logins(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Check login status for all platforms via CDP (no navigation, just check current state)."""
    platforms = body.get("platforms", list(ALL_PLATFORMS))
    results = await run_in_threadpool(check_platform_logins, platforms, CHROME_DEBUG_PORT)
    return {"results": results, "connected": is_chrome_debug_running(CHROME_DEBUG_PORT)}


@app.get("/api/social/login-status/{platform}")
async def api_social_login_status(platform: str) -> dict[str, Any]:
    """Check if the platform session is active via CDP login detection."""
    try:
        results = await run_in_threadpool(check_platform_logins, [platform], CHROME_DEBUG_PORT)
        status = results.get(platform, "error: unknown")
        return {"platform": platform, "logged_in": status == "logged_in", "status": status}
    except Exception as ex:
        return {"platform": platform, "logged_in": False, "error": str(ex)}


# ────────────────── scheduler / scraper plugins API ─────────────────────────

@app.get("/api/scheduler/status")
def api_scheduler_status() -> dict[str, Any]:
    """Scheduler state + last-run telemetry per niche + viral-queue backlog size."""
    return sched_module.status()


@app.get("/api/scheduler/plugins")
def api_scheduler_plugins() -> list[dict[str, Any]]:
    """All registered scraper plugin types + their config schemas (drives UI form gen)."""
    return available_types()


@app.post("/api/scheduler/run/{niche_name}")
def api_scheduler_run_now(niche_name: str) -> dict[str, Any]:
    """Manual trigger: run this niche's scrape+score+enqueue cycle right now."""
    return sched_module.trigger_now(niche_name)


@app.post("/api/scheduler/reload")
def api_scheduler_reload() -> dict[str, Any]:
    """Re-read niches.yaml and reconcile scheduled jobs. Call after niche config changes."""
    sched_module.reload_scheduler()
    return sched_module.status()


@app.post("/api/scheduler/pause-all")
def api_scheduler_pause_all() -> dict[str, Any]:
    """Pause all scraper jobs. Scrapers stop running until resume-all is called.
    State is saved to data/settings.json so it persists across restarts.
    """
    sched = sched_module.get_scheduler()
    paused = []
    if sched:
        for job in sched.get_jobs():
            try:
                job.pause()
                paused.append(job.id)
            except Exception:
                pass
    _save_setting("scraping_paused", True)
    return {"ok": True, "paused_jobs": paused}


@app.post("/api/scheduler/resume-all")
def api_scheduler_resume_all() -> dict[str, Any]:
    """Resume all scraper jobs that were paused."""
    sched = sched_module.get_scheduler()
    resumed = []
    if sched:
        for job in sched.get_jobs():
            try:
                job.resume()
                resumed.append(job.id)
            except Exception:
                pass
    _save_setting("scraping_paused", False)
    return {"ok": True, "resumed_jobs": resumed}


# ─── GLOBAL CONTENTOPS STATE — RUN / PAUSE / STOP ────────────────────────────
# 2026-05-28 — surfaces contentops.app_state in the dashboard navbar so the
# operator can pause/stop the WHOLE pipeline from any page. Backed by
# data/CONTENTOPS_STATE.json. Affects every ContentOps cron + manual fire;
# does NOT touch shared infra (Ollama, llama-server) used by CareerOps.

@app.get("/api/state/status")
def api_state_status() -> dict[str, Any]:
    """Return current run/pause/stop state + whether scripts should run."""
    try:
        from contentops.app_state import should_run, read_state
        ok, reason = should_run()
        return {"ok": True, "should_run": ok, "blocking_reason": reason,
                "state": read_state()}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


@app.post("/api/state/run")
def api_state_run() -> dict[str, Any]:
    """RUN — clear any pause/stop. ContentOps resumes immediately."""
    try:
        from contentops.app_state import start
        s = start(reason="dashboard: RUN clicked")
        return {"ok": True, "state": s}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


@app.post("/api/state/pause")
def api_state_pause(minutes: int = 30) -> dict[str, Any]:
    """PAUSE for N minutes. Auto-resumes when the window elapses."""
    try:
        from contentops.app_state import pause_for_minutes, pause_indefinitely
        if minutes <= 0:
            s = pause_indefinitely(reason="dashboard: PAUSE indefinite")
        else:
            s = pause_for_minutes(minutes, reason=f"dashboard: PAUSE {minutes}m")
        return {"ok": True, "state": s}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


@app.post("/api/state/stop")
def api_state_stop() -> dict[str, Any]:
    """STOP — hard stop. Operator must explicitly RUN to resume."""
    try:
        from contentops.app_state import stop
        s = stop(reason="dashboard: STOP clicked")
        return {"ok": True, "state": s}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


# ─── POST SCHEDULE — day plan view/adjust + social kill switch ───────────────
# 2026-06-13 — surfaces data/post_schedule.json (the day's auto-publish plan built
# by contentops.scheduler_plan) so the operator can SEE today's slots + status,
# shift a slot's time, regenerate, force-fire one slot, and toggle the social kill
# switch (the file-backed global halt on LIVE posting). The firer
# (scripts/fire_scheduled_post.py) runs on Windows Task Scheduler at each slot;
# these are the human controls over its plan. Never auto-publishes here — fire is
# operator-initiated and the plan only ever holds APPROVED renders (rule #8).

_CO_ROOT = Path(__file__).resolve().parents[2]
_PLAN_PATH = _CO_ROOT / "data" / "post_schedule.json"
_KILL_SWITCH = _CO_ROOT / "data" / "SOCIAL_KILL_SWITCH"


def _read_plan() -> dict[str, Any]:
    try:
        return json.loads(_PLAN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_plan_file(plan: dict[str, Any]) -> None:
    tmp = _PLAN_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_PLAN_PATH)


def _venv_py() -> Path:
    py = _CO_ROOT / ".venv" / "Scripts" / "python.exe"
    return py if py.exists() else Path(sys.executable)


@app.get("/api/post-schedule")
def api_post_schedule() -> dict[str, Any]:
    """Today's auto-publish plan + kill-switch + Chrome/CDP state for the Posting tab."""
    plan = _read_plan()
    ks_on = _KILL_SWITCH.exists()
    ks_reason = ""
    if ks_on:
        try:
            ks_reason = _KILL_SWITCH.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            ks_reason = ""
    state: dict[str, Any] = {}
    try:
        from contentops.app_state import should_run, read_state
        ok, reason = should_run()
        state = {"should_run": ok, "blocking_reason": reason, "state": read_state()}
    except Exception:
        pass
    try:
        from contentops import optimal_times as ot
        default_slots = list(ot.DAILY_SLOTS)
    except Exception:
        default_slots = []
    return {
        "ok": True,
        "plan": plan,
        "kill_switch": {"on": ks_on, "reason": ks_reason},
        "chrome": {"connected": is_chrome_debug_running(CHROME_DEBUG_PORT),
                   "port": CHROME_DEBUG_PORT},
        "state": state,
        "default_slots": default_slots,
    }


@app.post("/api/kill-switch")
def api_kill_switch(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Toggle the social kill switch. on=true HALTS all live posting (safe);
    on=false LIFTS the halt (re-enables scheduled + force posting — operator's call)."""
    from datetime import datetime
    on = bool(body.get("on"))
    reason = (body.get("reason") or "").strip()
    if on:
        txt = reason or f"Halted from dashboard {datetime.now().isoformat(timespec='seconds')}"
        _KILL_SWITCH.write_text(txt + "\n", encoding="utf-8")
        return {"ok": True, "on": True, "reason": txt}
    try:
        _KILL_SWITCH.unlink(missing_ok=True)
    except Exception as ex:
        return {"ok": False, "error": str(ex)}
    return {"ok": True, "on": False}


@app.post("/api/post-schedule/regenerate")
def api_post_schedule_regen() -> dict[str, Any]:
    """Rebuild today's plan from currently-approved, not-fully-posted renders."""
    try:
        r = subprocess.run([str(_venv_py()), "-m", "contentops.scheduler_plan"],
                           cwd=str(_CO_ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
    except Exception as ex:
        return {"ok": False, "error": str(ex)}
    return {"ok": r.returncode == 0, "return_code": r.returncode,
            "plan": _read_plan(), "stderr": (r.stderr or "")[-500:]}


@app.post("/api/post-schedule/slot-time")
def api_post_schedule_slot_time(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Change one slot's time (HH:MM) in today's plan. Affects today only."""
    import re
    old = (body.get("time") or "").strip()
    new = (body.get("new_time") or "").strip()
    if not re.match(r"^\d{2}:\d{2}$", new):
        return {"ok": False, "error": "new_time must be HH:MM"}
    plan = _read_plan()
    hit = None
    for s in plan.get("slots", []):
        if s.get("time") == old:
            s["time"] = new
            hit = s
            break
    if hit is None:
        return {"ok": False, "error": f"no slot at {old}"}
    plan["slots"].sort(key=lambda s: s.get("time", "99:99"))
    _write_plan_file(plan)
    return {"ok": True, "plan": plan}


@app.post("/api/post-schedule/fire")
def api_post_schedule_fire(body: dict[str, Any] = {}) -> dict[str, Any]:
    """Operator fire of a single slot. dry_run=true → preflight only (no posting,
    fast, returns output). Otherwise detaches the firer and returns immediately;
    the slot status updates in the plan (poll /api/post-schedule). force=true
    re-fires an already-posted/failed slot. The kill switch still gates real posts."""
    import os
    slot_time = (body.get("time") or "").strip()
    dry = bool(body.get("dry_run"))
    force = bool(body.get("force"))
    if not slot_time:
        return {"ok": False, "error": "time (HH:MM) required"}
    cmd = [str(_venv_py()), "scripts/fire_scheduled_post.py", "--slot", slot_time]
    if dry:
        cmd.append("--dry-run")
    if force:
        cmd.append("--force")
    if dry:
        try:
            r = subprocess.run(cmd, cwd=str(_CO_ROOT), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=90)
        except Exception as ex:
            return {"ok": False, "error": str(ex), "plan": _read_plan()}
        return {"ok": r.returncode == 0, "return_code": r.returncode, "dry_run": True,
                "output": (r.stdout or "")[-1500:], "plan": _read_plan()}
    # Real fire: detach so the HTTP request returns immediately. The firer marks the
    # slot "posting" then "posted"/"failed" (or HELD if the kill switch is on)
    # atomically, so the UI reflects progress by polling. Logs → data/scheduled_post.log.
    flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
    try:
        subprocess.Popen(cmd, cwd=str(_CO_ROOT),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
    except Exception as ex:
        return {"ok": False, "error": str(ex), "plan": _read_plan()}
    return {"ok": True, "fired": True, "background": True,
            "message": f"Firing slot {slot_time} in background — status will update."}


# ─── RENDER FOLDER DELETION (Studio multi-select) ────────────────────────────
# 2026-05-28 — operator request: "in studio i should be able to select and
# delete them which is delete the whole folder."  Deletes the entire render
# directory under data/renders/<id>/. Safety: only paths INSIDE the renders
# root are allowed (prevents path-traversal via crafted render_id), only
# directories that exist, only ones with a final.mp4 (so a typo doesn't
# nuke an unrelated dir).

@app.delete("/api/renders/{render_id}")
def api_renders_delete(render_id: str) -> dict[str, Any]:
    """Delete one render folder under data/renders/ or outputs/diagrams/."""
    import shutil
    root = Path(__file__).resolve().parents[2]
    # Sanitize: render_id must be a plain dirname (no slashes / dots)
    if "/" in render_id or "\\" in render_id or ".." in render_id or render_id.startswith("."):
        return {"ok": False, "error": "invalid render_id"}
    # News renders live in data/renders/<id>/; diagram_explainer output lives in
    # outputs/diagrams/<slug>/. Try each; same safety applies to both roots.
    for base in (root / "data" / "renders", root / "outputs" / "diagrams"):
        target = base / render_id
        try:
            # Resolve + verify it's actually inside this root (defense-in-depth)
            target_resolved = target.resolve()
            if not str(target_resolved).startswith(str(base.resolve())):
                continue  # path escape for this root -- try the next
            if not target_resolved.is_dir():
                continue
            if not (target_resolved / "final.mp4").exists():
                # Refuse to delete dirs that don't look like real renders.
                continue
            shutil.rmtree(target_resolved)
            return {"ok": True, "deleted": render_id}
        except Exception as ex:
            return {"ok": False, "error": str(ex)}
    return {"ok": False, "error": "not found in data/renders or outputs/diagrams"}


@app.post("/api/renders/delete-bulk")
def api_renders_delete_bulk(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Delete multiple render folders. Returns per-id success/failure."""
    ids = body.get("render_ids") or []
    if not isinstance(ids, list):
        return {"ok": False, "error": "render_ids must be a list"}
    results = []
    for rid in ids:
        results.append({"render_id": rid, "result": api_renders_delete(rid)})
    deleted = sum(1 for r in results if r["result"].get("ok"))
    return {"ok": True, "deleted_count": deleted, "total": len(ids), "results": results}


@app.get("/api/settings")
def api_settings() -> dict[str, Any]:
    """Return persistent app settings (scraping_paused, etc.)."""
    return _load_settings()


@app.post("/api/settings")
def api_save_settings(body: dict[str, Any]) -> dict[str, Any]:
    """Save one or more settings. Merges with existing settings.json."""
    settings = _load_settings()
    settings.update(body)
    _SETTINGS_PATH.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return settings


@app.get("/api/viral-queue")
def api_viral_queue() -> list[dict[str, Any]]:
    """Items that scored above their niche's viral_threshold, pending render."""
    from pathlib import Path as _P
    qdir = _P(__file__).resolve().parents[2] / "data" / "viral_queue"
    qdir.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(qdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:100]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


@app.delete("/api/viral-queue/{queue_file}")
def api_viral_queue_remove(queue_file: str) -> dict[str, Any]:
    """Remove an item from the viral queue (e.g. after successful render)."""
    from pathlib import Path as _P
    qdir = _P(__file__).resolve().parents[2] / "data" / "viral_queue"
    target = qdir / queue_file
    if not target.exists() or not target.is_file() or ".." in queue_file:
        raise HTTPException(404, "queue file not found")
    target.unlink()
    return {"removed": queue_file}


# ────────────────── Approval feedback loop API ──────────────────────────────
# Per CLAUDE.md social-marketing rule: "every rejection requires a comment;
# rejected artifacts are deleted from disk." The /api/reject endpoint enforces
# this and feeds contentops.feedback (which logs to data/rejections.jsonl and
# can be pattern-scanned later for improvement tickets).

@app.post("/api/reject/{script_id}")
def api_reject_script(script_id: int, body: dict[str, Any]) -> dict[str, Any]:
    """Record a rejection. Body must include `comment` (non-empty). Optional:
    `platform`, `delete_artifacts` (default true), `artifact_refs` (defaults to
    the entire data/renders/script_<id>/ tree).
    """
    from .. import feedback
    comment = (body.get("comment") or "").strip()
    if not comment:
        raise HTTPException(400, "comment required (non-empty) — house rule")
    try:
        row = feedback.record_rejection(
            script_id=script_id,
            comment=comment,
            platform=body.get("platform"),
            artifact_refs=body.get("artifact_refs"),
            delete_artifacts=bool(body.get("delete_artifacts", True)),
        )
        return {"ok": True, "row": row}
    except Exception as ex:
        raise HTTPException(500, f"reject failed: {ex}")


@app.post("/api/feedback/scan")
def api_feedback_scan(body: dict[str, Any] = None) -> dict[str, Any]:
    """Run pattern detection on data/rejections.jsonl. Returns the ticket list
    AND optionally appends a P2 summary to ./\operator-bridge\\inbox.md when
    `body.write=true` is passed."""
    from .. import feedback
    body = body or {}
    tickets = feedback.scan_for_patterns(
        window_days=int(body.get("window_days", 14)),
        min_count=int(body.get("min_count", 3)),
    )
    written = None
    if body.get("write"):
        written = feedback.write_tickets(tickets)
    return {"tickets": tickets, "written_to": str(written) if written else None}


@app.get("/api/feedback/recent")
def api_feedback_recent(days: int = 14) -> dict[str, Any]:
    """Return raw recent rejections — for the dashboard's feedback timeline view."""
    from datetime import datetime, timezone, timedelta
    from .. import feedback
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = feedback._read_rejections(since=since)
    return {"rows": rows, "count": len(rows), "since": since.isoformat()}


# ────────────────── social browser-puppeteer API ────────────────────────────
# Per-platform posting through persistent Chromium profiles. Bypasses the
# Meta/TikTok API-approval wall. See skill: social-media-browser-puppeteer

@app.get("/api/social/profiles")
def api_social_profiles() -> dict[str, Any]:
    """Which platform profiles exist on disk (i.e. operator has signed in). Dashboard
    uses this to show 🟢/⚪ per platform in the Social tab."""
    from pathlib import Path as _P
    root = _P(__file__).resolve().parents[2] / "browser-profiles"
    root.mkdir(parents=True, exist_ok=True)
    platforms = ["x", "instagram", "linkedin", "tiktok", "youtube-studio", "threads"]
    return {
        "root": str(root),
        "profiles": [
            {
                "platform": p,
                "exists": (root / p).exists() and any((root / p).iterdir()),
                "path": str(root / p),
            }
            for p in platforms
        ],
    }


@app.post("/api/social/x/post")
async def api_social_x_post(body: dict[str, Any]) -> dict[str, Any]:
    """Post a tweet. Body: {text, script_id (optional — pulls the rendered mp4)}.
    Returns {url, tweet_id, posted_at}. Runs in a thread so we don't block the event loop."""
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "text required")
    script_id = body.get("script_id")
    video_path = None
    if script_id is not None:
        from pathlib import Path as _P
        vp = RENDERS_DIR / f"script_{int(script_id)}" / "final.mp4"
        if vp.exists():
            video_path = vp
    try:
        from ..social import x as x_mod
        result = await run_in_threadpool(x_mod.post, text, video_path, True)
        return result
    except Exception as ex:
        raise HTTPException(500, f"post failed: {ex}")


@app.post("/api/social/x/reply")
async def api_social_x_reply(body: dict[str, Any]) -> dict[str, Any]:
    """Reply to a tweet. Body: {post_url, text}."""
    post_url = body.get("post_url")
    text = (body.get("text") or "").strip()
    if not post_url or not text:
        raise HTTPException(400, "post_url and text required")
    try:
        from ..social import x as x_mod
        return await run_in_threadpool(x_mod.reply, post_url, text, True)
    except Exception as ex:
        raise HTTPException(500, f"reply failed: {ex}")


@app.get("/api/social/x/inbox")
async def api_social_x_inbox(limit: int = 20) -> dict[str, Any]:
    """Current X mentions + DM previews. Polled by the dashboard every 5 min."""
    try:
        from ..social import x as x_mod
        mentions = await run_in_threadpool(x_mod.pull_new_mentions, None, limit)
        dms = await run_in_threadpool(x_mod.pull_new_dms, None, limit)
        return {"mentions": mentions, "dms": dms}
    except Exception as ex:
        raise HTTPException(500, f"inbox pull failed: {ex}")


@app.get("/api/wan2gp/health")
def api_wan2gp_health() -> dict[str, Any]:
    """Check if the Wan2GP microservice is reachable and which models are usable."""
    import os
    import requests as _r
    url = os.environ.get("WAN2GP_URL", "").strip()
    if not url:
        return {"enabled": False, "hint": "Set WAN2GP_URL in .env after starting services/wan2gp/server.py"}
    try:
        r = _r.get(f"{url.rstrip('/')}/health", timeout=5)
        return {"enabled": True, "url": url, **(r.json() if r.ok else {"error": r.status_code})}
    except Exception as ex:
        return {"enabled": True, "url": url, "reachable": False, "error": str(ex)}


@app.get("/api/items")
def items(niche: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    rows = db.list_items(niche=niche, limit=limit)
    return [dict(r) for r in rows]


@app.post("/api/produce-item/{item_id}")
async def api_produce_item(
    item_id: int,
    publish: bool = False,
    platforms: str = "linkedin,instagram,youtube,tiktok,x",
    lane: str | None = None,
) -> dict[str, Any]:
    """Operator clicked ONE scraped item ("the key") -> build the full video for
    THAT item (script -> voiceover -> video -> cover) and, if publish=True, post
    it. Backs the per-item "Produce" / "Produce & Post" buttons in the Items tab.

    Fire-and-forget: a single render takes minutes (posting adds more), so we
    spawn the `produce-item` CLI detached and return immediately with a job-log
    path the dashboard polls via GET /api/produce-item/status/{item_id}. The CLI
    is the single source of truth (same code the terminal uses) — the lane
    classifier files the item into news vs education so a hand-picked item lands
    in the SAME lane as an auto-picked one (no news/infographic merge)."""
    root = Path(__file__).resolve().parents[2]
    py = root / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = Path(sys.executable)

    # Posting honours the global kill switch up-front (publish_now re-checks).
    if publish:
        try:
            from .. import app_state
            ok, blocking = app_state.should_run()
            if not ok:
                return {"ok": False, "error": f"app state blocks posting: {blocking}",
                        "hint": "click RUN in the navbar first to clear the kill switch"}
        except Exception as ex:
            return {"ok": False, "error": f"app_state check failed: {ex}"}

    cmd = [str(py), "-m", "contentops", "produce-item", str(item_id)]
    if publish:
        cmd += ["--publish", "--platforms", platforms]
    if lane:
        cmd += ["--lane", lane]

    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "CONTENTOPS_USE_DEDICATED_CHROME": "1"}
    log_dir = root / "data" / "produce_item_jobs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"item_{item_id}.log"
    try:
        log_f = open(log_path, "w", encoding="utf-8", errors="replace", buffering=1)
        log_f.write(f"=== produce-item {item_id} publish={publish} "
                    f"platforms={platforms} lane={lane} at "
                    f"{__import__('datetime').datetime.now().isoformat()} ===\n")
        proc = subprocess.Popen(
            cmd, cwd=str(root), env=env,
            stdout=log_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as ex:
        return {"ok": False, "error": f"could not spawn produce-item: {ex}"}
    return {
        "ok": True, "fired": True, "item_id": item_id, "publish": publish,
        "platforms": platforms, "pid": proc.pid, "log_path": str(log_path),
        "hint": ("renders ~3-10 min then posts to " + platforms) if publish
                else "renders ~3-10 min; review in the Needs-approval tab",
    }


@app.get("/api/produce-item/status/{item_id}")
def api_produce_item_status(item_id: int) -> dict[str, Any]:
    """Poll a per-item produce job. State is inferred from the job log: the CLI
    prints one JSON blob when it finishes, so an empty/short log == still
    rendering, `"ok": true` == done, `"ok": false`/`error` == failed."""
    root = Path(__file__).resolve().parents[2]
    log_path = root / "data" / "produce_item_jobs" / f"item_{item_id}.log"
    if not log_path.exists():
        return {"item_id": item_id, "state": "none", "tail": ""}
    txt = log_path.read_text(encoding="utf-8", errors="replace")
    tail = txt[-1600:]
    low = tail.lower()
    if '"ok": true' in low or '"published": true' in low:
        state = "done"
    elif '"ok": false' in low or '"error":' in low:
        state = "error"
    else:
        state = "running"
    return {"item_id": item_id, "state": state, "tail": tail}


@app.get("/api/scripts")
def scripts(limit: int = 50) -> list[dict[str, Any]]:
    rows = db.list_scripts(limit=limit)
    out = []
    for r in rows:
        d = dict(r)
        d["hashtags"] = json.loads(d.get("hashtags") or "[]")
        d["video_url"] = _script_video_url(d["id"])
        d["artifacts"] = _script_render_artifacts(d["id"])
        out.append(d)
    return out


@app.get("/api/patterns")
def patterns(limit: int = 20) -> list[dict[str, Any]]:
    return influencers.list_patterns(limit=limit)


@app.get("/api/alerts")
def alerts(limit: int = 20) -> list[dict[str, Any]]:
    return viral.recent_alerts(limit=limit)


@app.get("/api/runs")
def runs(limit: int = 20) -> list[dict[str, Any]]:
    # 2026-05-30 cleanup: orchestrator deleted. Runs are now logged by
    # contentops.motion_diagram_daily to data/motion_diagram_daily_log.jsonl.
    log_path = Path(__file__).resolve().parents[2] / "data" / "motion_diagram_daily_log.jsonl"
    if not log_path.exists():
        return []
    runs_list: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            runs_list.append(json.loads(line))
        except Exception:
            pass
    return list(reversed(runs_list))


@app.post("/api/scrape")
async def api_scrape(niche: str) -> dict[str, Any]:
    matched, inserted = await run_in_threadpool(scrape_niche, niche)
    return {"niche": niche, "matched": matched, "inserted": inserted}


@app.post("/api/score")
async def api_score(niche: str) -> dict[str, Any]:
    n = await run_in_threadpool(score_niche, niche)
    return {"niche": niche, "scored": n}


@app.post("/api/script")
async def api_script(niche: str, limit: int = 3, min_score: float = 70.0) -> dict[str, Any]:
    # 2026-05-30 cleanup: the contentops.scripts.generate_for_niche path was the
    # old linear writer that fed gold_explainer_pipeline. Both are gone; scripts
    # are now authored inside the per-lane pipelines (make_news_video,
    # make_diagram_video). This endpoint is a stub for backward compat with the
    # dashboard UI; UI should not call it for new work.
    raise HTTPException(status_code=410, detail=(
        "deprecated: use scripts/make_news_video.py --topic <t> or "
        "scripts/make_diagram_video.py --topic <t>; this endpoint will be removed"))


@app.post("/api/run-pipeline")
async def api_run_pipeline() -> dict[str, Any]:
    """Fire ONE full agentic OODA cycle NOW — observe → plan → render → QA →
    dispatch (subject to approval gate + per-platform caps + SOCIAL_KILL_SWITCH).

    2026-05-31: rewired from `motion_diagram_daily.run_daily_mix` (renders +
    stages for approval only — no dispatch step) to the full agentic loop
    (renders AND dispatches). Operator complaint: "click RUN, nothing posts"
    — that was correct, motion_diagram_daily doesn't post by design. The
    interactive 'fire now' button needs the dispatch leg, which lives in the
    agentic loop. Cron path (ContentOps_Agentic_24x7) is unchanged.

    Fire-and-forget: the cycle takes ~5–15 min and streams its output to
    `data/agentic_24x7.log`. Returns immediately with the spawned PID so the
    dashboard can update toast text. Dashboard polls /api/runs for progress.
    """
    # Guard: respect the global kill switch. State must be 'running' or the
    # spawned cycle will exit on its first should_run() check anyway. We bail
    # early with a friendly error so the operator sees the cause.
    try:
        from .. import app_state
        ok, blocking = app_state.should_run()
        if not ok:
            return {
                "ok": False,
                "error": f"app state blocks run: {blocking}",
                "hint": "click RUN in the navbar first to clear the kill switch",
            }
    except Exception as ex:
        return {"ok": False, "error": f"app_state check failed: {ex}"}

    # Build the subprocess command. .venv python + contentops.agentic entry-point.
    root = Path(__file__).resolve().parents[2]
    py = root / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = Path(sys.executable)
    log_path = root / "data" / "agentic_24x7.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # --dispatch is the operator-explicit fan-out flag (the cron path skips it
    # for safety — rule #8). A dashboard RUN click is operator-explicit by
    # definition, so we pass --dispatch here. publish_now still honors the
    # SOCIAL_KILL_SWITCH file + per-platform daily caps regardless.
    cmd = [str(py), "-m", "contentops.agentic", "run",
           "--max-cycles", "1", "--stagger-s", "30", "--dispatch"]

    # UTF-8 for the child — scraped titles often contain emoji + the stdout
    # default on Windows is cp1252 which crashes on them (same fix shipped
    # for cleanup_queue.bat / agentic_24x7.bat / scrape_inspiration.bat).
    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        log_f = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        log_f.write(f"\n=== /api/run-pipeline fired at "
                    f"{__import__('datetime').datetime.now().isoformat()} ===\n")
        proc = subprocess.Popen(
            cmd, cwd=str(root), env=env,
            stdout=log_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as ex:
        return {"ok": False, "error": f"could not spawn cycle: {ex}"}
    return {
        "ok": True,
        "fired": True,
        "pid": proc.pid,
        "log_path": str(log_path),
        "hint": "cycle takes ~5–15 min; tail data/agentic_24x7.log or watch /api/runs",
    }


@app.post("/api/manual-burst")
async def api_manual_burst(body: dict[str, Any]) -> dict[str, Any]:
    """Operator-explicit burst: scrape → render → post, reusing existing handlers.

    Body: {"lane_counts": {"education":2,"news":1}, "niches": "all"|"a,b",
           "platforms": ["linkedin","x",...], "dry_run": false}

    Fire-and-forget like /api/run-pipeline: spawns contentops.manual_burst as a
    detached subprocess and returns immediately. The dashboard polls
    /api/manual-burst/status. Returns 409 if a burst is already running."""
    root = Path(__file__).resolve().parents[2]
    import os, time, json as _json

    # Guard 1: global kill switch (friendly early-out; burst would bail anyway).
    try:
        from .. import app_state
        ok, blocking = app_state.should_run()
        if not ok:
            return {"ok": False, "error": f"app state blocks run: {blocking}",
                    "hint": "click RUN in the navbar first"}
    except Exception as ex:
        return {"ok": False, "error": f"app_state check failed: {ex}"}

    # Guard 2: don't spawn a second burst. Check the lock (30-min stale).
    lock = root / "data" / "manual_burst.lock"
    if lock.exists() and (time.time() - lock.stat().st_mtime) < 30 * 60:
        raise HTTPException(status_code=409, detail="a manual burst is already running")

    lane_counts = body.get("lane_counts") or {}
    if not isinstance(lane_counts, dict) or not any(int(v or 0) > 0 for v in lane_counts.values()):
        return {"ok": False, "error": "lane_counts must have at least one lane > 0"}
    niches = body.get("niches") or "all"
    if isinstance(niches, list):
        niches = ",".join(niches)
    platforms = body.get("platforms") or []
    dry_run = bool(body.get("dry_run"))

    py = root / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = Path(sys.executable)
    cmd = [str(py), "-m", "contentops.manual_burst",
           "--lane-counts", _json.dumps(lane_counts),
           "--niches", str(niches)]
    if platforms:
        cmd += ["--platforms", ",".join(platforms)]
    if dry_run:
        cmd += ["--dry-run"]

    log_path = root / "data" / "manual_burst.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        log_f = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        log_f.write(f"\n=== /api/manual-burst fired at "
                    f"{__import__('datetime').datetime.now().isoformat()} ===\n")
        proc = subprocess.Popen(
            cmd, cwd=str(root), env=env,
            stdout=log_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as ex:
        return {"ok": False, "error": f"could not spawn burst: {ex}"}
    return {"ok": True, "fired": True, "pid": proc.pid,
            "log_path": str(log_path),
            "hint": "burst of N videos ≈ 30–90 min; poll /api/manual-burst/status"}


@app.get("/api/manual-burst/status")
def api_manual_burst_status() -> dict[str, Any]:
    """Current burst status (state: scraping|rendering|posting|done|error).
    Returns {"state":"idle"} when no burst has run yet."""
    root = Path(__file__).resolve().parents[2]
    sp = root / "data" / "manual_burst_status.json"
    import time
    if not sp.exists():
        return {"state": "idle"}
    try:
        st = json.loads(sp.read_text(encoding="utf-8"))
    except Exception as ex:
        return {"state": "unknown", "error": str(ex)}
    # Reconcile a crashed burst: status says running but the lock is gone/stale.
    lock = root / "data" / "manual_burst.lock"
    running = st.get("state") in ("scraping", "rendering", "posting")
    lock_fresh = lock.exists() and (time.time() - lock.stat().st_mtime) < 30 * 60
    st["running"] = bool(running and lock_fresh)
    if running and not lock_fresh:
        st["state"] = "error"
        st["stale"] = True
    return st


@app.post("/api/refresh-influencers")
async def api_refresh_influencers() -> list[dict[str, Any]]:
    return await run_in_threadpool(influencers.watch_all)


@app.post("/api/publish/{script_id}")
async def api_publish(script_id: int, integration_ids: list[str], mode: str = "draft") -> dict[str, Any]:
    """Redirect: use /api/browser-post/<script_id> instead — Postiz removed."""
    raise HTTPException(
        status_code=410,
        detail="Postiz removed. Use /api/browser-post/<script_id> with platforms list instead.",
    )


@app.get("/api/postiz/integrations")
def api_integrations() -> list[dict[str, Any]]:
    """Postiz removed — returns empty list so dashboard doesn't error."""
    return []


@app.get("/api/queue")
def api_queue() -> dict[str, Any]:
    s = production_queue.status_summary()
    s["pending_ids"] = production_queue.pending_ids()
    return s


@app.get("/api/niches")
def api_niches() -> dict[str, Any]:
    return load_niches()


@app.post("/api/niches/{name}")
def api_update_niche(name: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Merge-update one niche. Recognized flags: auto_publish (bool),
    scrape_interval_minutes (int), target_channels (list[str]),
    viral_threshold (int), keywords, sources.

    Any change to `scrape_interval_minutes` or `sources` auto-reloads the scheduler
    so the new interval takes effect immediately (no dashboard restart needed)."""
    merged = update_niche_settings(name, settings)
    # Reload scheduler so interval / sources changes take effect on next tick
    try:
        sched_module.reload_scheduler()
    except Exception:
        pass
    return merged


@app.delete("/api/niches/{name}")
def api_delete_niche(name: str) -> dict[str, Any]:
    ok = delete_niche(name)
    if not ok:
        raise HTTPException(status_code=404, detail=f"niche {name} not found")
    # Cancel the scheduled job for the removed niche
    try:
        sched_module.reload_scheduler()
    except Exception:
        pass
    return {"ok": True, "name": name}


@app.get("/api/creators")
def api_creators() -> list[dict[str, Any]]:
    return influencers.list_creators()


@app.post("/api/creators")
def api_add_creator(creator: dict[str, Any]) -> dict[str, Any]:
    try:
        return influencers.add_creator(creator)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/creators/{name}")
def api_remove_creator(name: str, platform: str = "youtube") -> dict[str, Any]:
    ok = influencers.remove_creator(name, platform)
    if not ok:
        raise HTTPException(status_code=404, detail=f"creator {name} ({platform}) not in watchlist")
    return {"ok": True, "name": name, "platform": platform}


@app.get("/api/creators/{name}")
def api_creator_detail(name: str) -> dict[str, Any]:
    d = influencers.creator_detail(name)
    if d is None:
        raise HTTPException(status_code=404, detail=f"creator {name} not in watchlist")
    return d


# ---- Browser-automation publisher (Manus-style) ---------------------------

@app.get("/api/browser/platforms")
def api_browser_platforms() -> list[dict[str, Any]]:
    """List platforms supported by the browser-automation recipe (no OAuth)."""
    return [
        {"key": k, "display_name": v["display_name"], "entrypoint": v["entrypoint"], "caption_limit": v["caption_limit"]}
        for k, v in browser_publisher.PLATFORM_RECIPES.items()
    ]


@app.get("/api/browser/jobs")
def api_browser_jobs() -> dict[str, Any]:
    """List pending/done/failed browser-post jobs so the UI can show status."""
    jd = browser_publisher.JOBS_DIR
    done = browser_publisher.DONE_DIR
    failed = browser_publisher.FAILED_DIR
    out: dict[str, Any] = {"pending": [], "done": [], "failed": []}
    for d, key in ((jd, "pending"), (done, "done"), (failed, "failed")):
        if not d.exists():
            continue
        for p in sorted(d.glob("*.json")):
            if key == "pending" and p.parent != jd:
                continue
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
                out[key].append({
                    "script_id": j.get("script_id"),
                    "queued_at": j.get("queued_at"),
                    "targets": [{"platform": t["platform"], "status": t["status"],
                                 "result_url": (t.get("result") or {}).get("url")} for t in j.get("targets", [])],
                })
            except Exception:
                continue
    return out


@app.post("/api/browser-post/{script_id}")
def api_browser_post(script_id: int, body: dict[str, Any]) -> dict[str, Any]:
    """Queue a browser-automation post for this script. Body: {platforms: [...], video_path?: str}.
    If video_path is omitted, uses data/renders/script_<id>/final.mp4 if it exists, else text-only."""
    platforms = body.get("platforms", [])
    if not platforms:
        raise HTTPException(status_code=400, detail="platforms list required")

    # Find the script
    rows = db.list_scripts(limit=500)
    row = next((r for r in rows if r["id"] == script_id), None)
    if not row:
        raise HTTPException(status_code=404, detail=f"script {script_id} not found")
    hashtags = json.loads(row["hashtags"] or "[]")

    # Resolve video path: user-supplied > default renders dir > empty (text-only post)
    vp = body.get("video_path") or str(RENDERS_DIR / f"script_{script_id}" / "final.mp4")
    if not Path(vp).exists():
        vp = ""  # text-only post; some platforms support this

    try:
        path = browser_publisher.queue_browser_post(
            script_id=script_id,
            platforms=platforms,
            video_path=vp,
            hook=row["hook"],
            body=row["body"],
            cta=row["cta"],
            hashtags=hashtags,
        )
        return {"ok": True, "script_id": script_id, "job_path": str(path), "targets": platforms, "video_path": vp or None}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/enqueue/{script_id}")
def api_enqueue(script_id: int) -> dict[str, Any]:
    p = production_queue.enqueue(script_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"script {script_id} not found")
    return {"script_id": script_id, "queue_path": str(p)}


@app.post("/api/approve/{script_id}")
async def api_approve(script_id: int, body: dict[str, Any] = {}) -> dict[str, Any]:
    """Approve a produced script — queues a browser-post job for all connected platforms.
    Body (optional): {platforms: ["x", "instagram", ...]}
    Defaults to all PLATFORM_RECIPES keys if platforms not specified.
    """
    platforms = body.get("platforms") or list(browser_publisher.PLATFORM_RECIPES.keys())
    rows = db.list_scripts(limit=500)
    row = next((r for r in rows if r["id"] == script_id), None)
    if not row:
        raise HTTPException(status_code=404, detail=f"script {script_id} not found")
    import json as _json
    hashtags = _json.loads(row["hashtags"] or "[]")
    vp = str(RENDERS_DIR / f"script_{script_id}" / "final.mp4")
    if not Path(vp).exists():
        vp = ""
    path = browser_publisher.queue_browser_post(
        script_id=script_id, platforms=platforms,
        video_path=vp, hook=row["hook"], body=row["body"],
        cta=row["cta"], hashtags=hashtags,
    )
    return {"ok": True, "script_id": script_id, "job_path": str(path), "targets": platforms}


@app.get("/api/posts")
def api_posts(days: int = 30) -> list[dict[str, Any]]:
    """Return completed browser-post jobs from browser_jobs/done/ as post records."""
    out = []
    done_dir = browser_publisher.DONE_DIR
    if not done_dir.exists():
        return []
    for p in sorted(done_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            job = json.loads(p.read_text(encoding="utf-8"))
            for t in job.get("targets", []):
                if t.get("status") == "posted":
                    out.append({
                        "script_id": job.get("script_id"),
                        "platform": t.get("platform"),
                        "posted_at": job.get("queued_at"),
                        "url": (t.get("result") or {}).get("url"),
                        "caption_preview": (t.get("caption") or "")[:120],
                    })
        except Exception:
            continue
    return out[:100]


# --- Report (honest post-log analytics) --------------------------------
# The "Published" tab historically read browser_jobs/done/ (usually empty) with a
# field shape the renderer never matched, so it always showed 0 despite a rich
# data/post_log.jsonl. This endpoint is the single source of truth for "what did
# we post, where, when, and did it actually land" — parsed straight from
# post_log.jsonl with HONEST status buckets (posted vs failed vs verify_failed vs
# chrome_down vs ...), never an optimistic success assumption.

_POST_LOG = Path(__file__).resolve().parents[2] / "data" / "post_log.jsonl"

# Statuses in post_log.jsonl that mean the post actually went live. Everything
# else is a non-success — bucketed and surfaced rather than assumed-posted.
_POSTED_OK = {"posted"}


def _title_from_render_dir(render_dir: str) -> str:
    """Human title from a render_dir path basename (the only title we have here)."""
    if not render_dir:
        return "(untitled)"
    base = Path(str(render_dir).replace("\\", "/")).name
    return base.replace("_", " ").replace("-", " ").strip().title()[:90] or "(untitled)"


def _post_log_report(days: int = 30, recent_limit: int = 60) -> dict[str, Any]:
    """Parse data/post_log.jsonl into an honest posting report.

    Returns {summary, by_platform, by_day, recent}. Lifetime totals (the dataset
    is small); `recent` is capped and `by_day` is the trailing 14 days. Every row
    is bucketed by its REAL status — no optimistic success assumption.
    """
    rows: list[dict[str, Any]] = []
    if _POST_LOG.exists():
        for line in _POST_LOG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue

    def _ts(r: dict[str, Any]) -> str:
        return r.get("posted_at") or r.get("timestamp") or ""

    rows.sort(key=_ts)

    total = len(rows)
    buckets: dict[str, int] = {}
    verified_true = 0
    by_plat: dict[str, dict[str, Any]] = {}
    by_day: dict[str, dict[str, int]] = {}

    for r in rows:
        status = (r.get("status") or "unknown").strip() or "unknown"
        is_ok = status in _POSTED_OK
        ver = r.get("verified") is True
        buckets[status] = buckets.get(status, 0) + 1
        if ver:
            verified_true += 1
        plat = (r.get("platform") or "unknown").strip() or "unknown"
        ts = _ts(r)
        pp = by_plat.setdefault(plat, {
            "platform": plat, "attempts": 0, "posted": 0, "failed": 0,
            "verified": 0, "last_post_at": None, "last_status": None,
        })
        pp["attempts"] += 1
        pp["posted"] += 1 if is_ok else 0
        pp["failed"] += 0 if is_ok else 1
        pp["verified"] += 1 if ver else 0
        if ts and (pp["last_post_at"] is None or ts > pp["last_post_at"]):
            pp["last_post_at"] = ts
            pp["last_status"] = status
        day = ts[:10] if ts else ""
        if day:
            d = by_day.setdefault(day, {"day": day, "posted": 0, "failed": 0})
            d["posted"] += 1 if is_ok else 0
            d["failed"] += 0 if is_ok else 1

    posted = buckets.get("posted", 0)
    failed = total - posted
    success_rate = round(100.0 * posted / total, 1) if total else 0.0

    recent: list[dict[str, Any]] = []
    for r in reversed(rows):  # newest first
        recent.append({
            "posted_at": _ts(r),
            "platform": r.get("platform") or "unknown",
            "status": r.get("status") or "unknown",
            "verified": r.get("verified") is True,
            "title": _title_from_render_dir(r.get("render_dir") or ""),
            "url": r.get("url") or "",
            "video": r.get("video") or "",
        })
        if len(recent) >= recent_limit:
            break

    day_trend = [by_day[k] for k in sorted(by_day.keys())][-14:]
    plat_list = sorted(by_plat.values(), key=lambda x: x["attempts"], reverse=True)

    return {
        "summary": {
            "total": total,
            "posted": posted,
            "failed": failed,
            "verified": verified_true,
            "success_rate": success_rate,
            "buckets": dict(sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)),
            "first_post_at": _ts(rows[0]) if rows else None,
            "last_post_at": _ts(rows[-1]) if rows else None,
        },
        "by_platform": plat_list,
        "by_day": day_trend,
        "recent": recent,
    }


@app.get("/api/report")
def api_report(days: int = 30) -> dict[str, Any]:
    """Honest posting report parsed from data/post_log.jsonl (see _post_log_report)."""
    try:
        return _post_log_report(days=days)
    except Exception as ex:
        return {"summary": {"total": 0, "posted": 0, "failed": 0, "verified": 0,
                            "success_rate": 0.0, "buckets": {}, "error": str(ex)},
                "by_platform": [], "by_day": [], "recent": []}


# --- HTML UI -----------------------------------------------------------

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>ContentOps</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  :root{
    --bg:#0F1419; --panel:#1a2028; --border:#2a323c;
    --text:#e6e9ed; --muted:#8a96a4;
    --gold:#D4A843; --teal:#2DD4BF; --red:#f87171; --green:#4ade80;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;font-size:14px;line-height:1.45}
  header{padding:14px 20px;background:#0a0e11;border-bottom:1px solid var(--border);display:flex;align-items:center;gap:18px;flex-wrap:wrap}
  header h1{margin:0;font-size:16px;font-weight:600;color:var(--gold)}
  header h1 span.sub{color:var(--muted);font-weight:400;font-size:12px;margin-left:6px}
  header .pill{padding:2px 8px;border-radius:10px;font-size:11px;background:#2a323c;color:var(--muted)}
  header .pill.ok{color:var(--green)} header .pill.bad{color:var(--red)}
  .bar{padding:10px 20px;background:#141a21;border-bottom:1px solid var(--border);display:flex;gap:8px;flex-wrap:wrap}
  .bar button{background:var(--teal);color:#001;border:none;padding:6px 12px;border-radius:5px;font-weight:600;cursor:pointer;font-size:12px}
  .bar button:hover{opacity:.88} .bar button.gold{background:var(--gold)} .bar button.ghost{background:#2a323c;color:var(--text)}
  .bar .spacer{flex:1}
  main{padding:16px 20px;display:grid;grid-template-columns:1.35fr .65fr;gap:16px}
  section{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:14px}
  section h2{margin:0 0 8px;font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);font-weight:600}
  table{width:100%;border-collapse:collapse;font-size:12px}
  th,td{text-align:left;padding:5px 7px;border-bottom:1px solid var(--border);vertical-align:top}
  th{color:var(--muted);font-weight:500;font-size:11px;text-transform:uppercase}
  td.score{font-family:var(--mono);text-align:right;color:var(--gold)}
  td.mono{font-family:var(--mono);color:var(--muted);font-size:11px}
  .hook{font-weight:600;color:var(--teal)}
  .status{font-size:10px;padding:1px 6px;border-radius:8px;background:#2a323c;color:var(--muted)}
  .status.scored{color:var(--gold)} .status.scripted{color:var(--teal)} .status.queued{color:var(--gold)}
  .status.published{color:var(--green)} .status.failed{color:var(--red)} .status.draft{color:var(--muted)}
  pre{font-family:var(--mono);font-size:11px;background:#0a0e11;padding:10px;border-radius:4px;overflow:auto;max-height:180px;margin:0}
  .tabs{display:flex;gap:3px;margin-bottom:10px;flex-wrap:wrap}
  .tab{padding:5px 11px;background:#141a21;border:1px solid var(--border);border-radius:5px;cursor:pointer;font-size:12px;color:var(--muted)}
  .tab.active{background:var(--panel);color:var(--gold);border-color:var(--gold)}
  .tab .badge{margin-left:5px;background:var(--border);color:var(--text);padding:1px 6px;border-radius:8px;font-size:10px}
  .alert{padding:6px 10px;background:#2a1a1a;border-left:3px solid var(--red);margin-bottom:5px;border-radius:4px;font-size:12px}
  .alert .k{color:var(--red);font-weight:600;margin-right:6px}
  .run-line{font-family:var(--mono);font-size:11px;padding:4px 0;border-bottom:1px solid var(--border)}
  .run-line .ok{color:var(--green)} .run-line .err{color:var(--red)}
  .channel{padding:10px;background:#141a21;border-radius:6px;border:1px solid var(--border);margin-bottom:8px;display:flex;align-items:center;gap:10px}
  .channel .prov{background:var(--border);color:var(--teal);padding:3px 8px;border-radius:4px;font-size:10px;font-weight:600;text-transform:uppercase}
  .channel .n{font-weight:600}
  .chip{display:inline-block;padding:2px 8px;background:#141a21;border:1px solid var(--border);border-radius:10px;font-size:10px;color:var(--muted);margin-right:4px}
  .chip.sel{color:var(--gold);border-color:var(--gold)}
  .chip input{margin-right:4px}
  .script-card{margin-bottom:14px;padding:12px;background:#141a21;border-radius:6px;border:1px solid var(--border)}
  .script-actions{margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .mini{background:#2a323c;color:var(--text);border:none;padding:4px 10px;border-radius:4px;font-size:11px;cursor:pointer}
  .mini.go{background:var(--gold);color:#001;font-weight:600}
  .mini.warn{background:#2a1a1a;color:var(--red)}
  .mini:hover{opacity:.85}
  .q-row{padding:5px 7px;display:flex;justify-content:space-between;border-bottom:1px solid var(--border);font-size:12px}
  .q-count{font-family:var(--mono);color:var(--gold);font-weight:600}
  a{color:var(--teal);text-decoration:none} a:hover{text-decoration:underline}
  .toast{position:fixed;bottom:20px;right:20px;padding:10px 16px;background:var(--panel);border:1px solid var(--border);border-radius:6px;font-size:12px;max-width:320px;z-index:9999;opacity:0;transform:translateY(10px);transition:all .25s}
  .toast.show{opacity:1;transform:translateY(0)}
  .toast.ok{border-color:var(--green)} .toast.err{border-color:var(--red)}
  /* 2026-05-28 — PAUSE popover styling. Each option is full-width, left-aligned,
     with a subtle hover state. Matches the dashboard's dark/gold theme. */
  .pause-opt{display:block;width:100%;text-align:left;padding:8px 14px;background:transparent;color:var(--text);border:none;cursor:pointer;font-size:12px;font-weight:500;font-family:inherit}
  .pause-opt:hover{background:#141a21;color:var(--gold)}
</style>
</head>
<body>
<header>
  <h1>ContentOps <span class=sub>scrape → video → post</span></h1>
  <span id="h-llm" class="pill">LLM: …</span>
  <span id="h-browser" class="pill">Chrome: …</span>
  <span id="h-niches" class="pill"></span>
  <span style="flex:1"></span>
  <!-- 2026-05-28 — GLOBAL STATE controls (whole-system pause/resume/stop) -->
  <span id="h-state" class="pill" title="ContentOps state — paused/running/stopped">State: …</span>
  <button id="btn-state-run"   onclick="stateAction('run')"   class="pill" style="background:var(--green);color:#001;border:none;cursor:pointer;font-weight:600" title="Run all ContentOps cycles">▶ RUN</button>
  <!-- 2026-05-28 — replaced native window.prompt() with a styled popover. The
       wrapper is position:relative so the absolute-positioned menu anchors to
       the button. Clicking the button toggles the menu; each item fires a
       different preset pause duration. Closes on outside-click via window listener. -->
  <span style="position:relative">
    <button id="btn-state-pause" onclick="togglePauseMenu(event)" class="pill" style="background:var(--gold);color:#001;border:none;cursor:pointer;font-weight:600" title="Pause for a preset duration">⏸ PAUSE ▾</button>
    <div id="pause-menu" style="display:none;position:absolute;top:100%;right:0;margin-top:6px;background:var(--panel);border:1px solid var(--gold);border-radius:6px;box-shadow:0 6px 16px rgba(0,0,0,.5);min-width:170px;z-index:1000;overflow:hidden">
      <button onclick="firePause(15)" class="pause-opt">⏸ Pause 15 min</button>
      <button onclick="firePause(30)" class="pause-opt">⏸ Pause 30 min</button>
      <button onclick="firePause(60)" class="pause-opt">⏸ Pause 1 hour</button>
      <button onclick="firePause(180)" class="pause-opt">⏸ Pause 3 hours</button>
      <div style="height:1px;background:var(--border)"></div>
      <button onclick="firePause(0)" class="pause-opt" style="color:var(--red)">⏹ Pause indefinitely</button>
    </div>
  </span>
  <button id="btn-state-stop"  onclick="stateAction('stop')"  class="pill" style="background:var(--red);color:#fff;border:none;cursor:pointer;font-weight:600" title="Hard-stop until you click RUN">⏹ STOP</button>
  <button id="btn-scraping-toggle" class="pill" style="background:var(--border);border:none;cursor:pointer" onclick="toggleScraping()">Scraping: …</button>
  <button onclick="showTab('connections')" class="pill" style="background:var(--border);border:none;cursor:pointer;color:var(--teal)">🔌 Connect</button>
  <button id="btn-bot-view" onclick="botChromeView()" class="pill" style="background:var(--border);border:none;cursor:pointer;color:var(--gold)" title="Bring the bot's off-screen Chrome on-screen to watch it post/clean, then hide it again">👁 Watch bot</button>
</header>

<div class="bar">
  <button onclick="runPipeline()" id="btn-run">▶ Run pipeline</button>
  <button onclick="toggleBurstPanel()" id="btn-burst" class="ghost" style="color:var(--teal);border-color:var(--teal)" title="Operator burst: scrape → render → post extra videos now (reuses scheduled handlers; daily cron unchanged)">⚡ Manual burst</button>
  <span id="burst-pill" class="pill" style="display:none;background:var(--border)"></span>
  <button onclick="refreshInfluencers()" class="gold">Refresh influencers</button>
  <button onclick="scrapeOne()" class="ghost">Scrape one niche</button>
  <div class="spacer"></div>
  <button onclick="reload()" class="ghost">Reload</button>
</div>

<div id="burst-panel" style="display:none;margin:0 12px 10px;padding:12px 14px;border:1px solid var(--teal);border-radius:8px;background:var(--card,#111)">
  <div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-end">
    <div>
      <div style="font-size:11px;opacity:.7;margin-bottom:4px">Lane counts (0–3)</div>
      <label style="margin-right:10px">News <input id="burst-news"  type="number" min="0" max="3" value="1" style="width:46px"></label>
      <label style="margin-right:10px">Education <input id="burst-education" type="number" min="0" max="3" value="1" style="width:46px"></label>
      <label>Security <input id="burst-security" type="number" min="0" max="3" value="1" style="width:46px"></label>
    </div>
    <div>
      <div style="font-size:11px;opacity:.7;margin-bottom:4px">Niches</div>
      <input id="burst-niches" type="text" value="all" placeholder="all or AI,Cybersecurity" style="width:170px">
    </div>
    <div>
      <div style="font-size:11px;opacity:.7;margin-bottom:4px">Platforms</div>
      <label style="margin-right:8px"><input id="burst-pf-linkedin" type="checkbox" checked> LinkedIn</label>
      <label style="margin-right:8px"><input id="burst-pf-x" type="checkbox" checked> X</label>
      <label style="margin-right:8px"><input id="burst-pf-instagram" type="checkbox" checked> Instagram</label>
      <label><input id="burst-pf-youtube" type="checkbox" checked> YouTube</label>
    </div>
    <div style="display:flex;gap:8px;align-items:center">
      <label style="font-size:12px"><input id="burst-dry" type="checkbox"> dry-run</label>
      <button onclick="startBurst()" id="btn-burst-start" class="gold">Start burst</button>
    </div>
  </div>
  <div id="burst-status-line" style="margin-top:8px;font-size:12px;opacity:.8"></div>
</div>

<main>
  <section>
    <div class="tabs">
      <div class="tab active" data-tab="items">Items <span class="badge" id="b-items">0</span></div>
      <div class="tab" data-tab="scripts">Scripts <span class="badge" id="b-scripts">0</span></div>
      <div class="tab" data-tab="approval">Needs approval <span class="badge" id="b-appr">0</span></div>
      <div class="tab" data-tab="posts">📊 Report <span class="badge" id="b-posts">0</span></div>
      <div class="tab" data-tab="channels">Channels <span class="badge" id="b-chan">0</span></div>
      <div class="tab" data-tab="queue">Queue <span class="badge" id="b-q">0</span></div>
      <div class="tab" data-tab="niches">Niches <span class="badge" id="b-niche">0</span></div>
      <div class="tab" data-tab="creators">Creators <span class="badge" id="b-creators">0</span></div>
      <div class="tab" data-tab="scheduler">Scheduler <span class="badge" id="b-sched">0</span></div>
      <div class="tab" data-tab="posting">📮 Posting <span class="badge" id="b-posting">0</span></div>
      <div class="tab" data-tab="connections">🔌 Connect <span class="badge" id="b-conn">0</span></div>
      <div class="tab" data-tab="patterns">Patterns</div>
      <div class="tab" data-tab="studio">🎬 Studio <span class="badge" id="b-studio">0</span></div>
    </div>
    <div id="items-controls" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:4px 0 10px">
      <span style="color:var(--muted);font-size:12px">Sort</span>
      <select id="items-sort" onchange="renderItems()" style="background:#0a0e11;color:var(--text);border:1px solid #223;border-radius:4px;padding:3px 6px;font-size:12px">
        <option value="score">Rank (score high→low)</option>
        <option value="recent">Newest scraped</option>
        <option value="niche">Niche (A→Z)</option>
      </select>
      <span style="color:var(--muted);font-size:12px;margin-left:6px">Niche</span>
      <select id="items-niche" onchange="renderItems()" style="background:#0a0e11;color:var(--text);border:1px solid #223;border-radius:4px;padding:3px 6px;font-size:12px">
        <option value="">all</option>
      </select>
      <span style="flex:1"></span>
      <span style="color:var(--muted);font-size:11px">Click an item's <b style="color:var(--teal)">Produce &amp; Post</b> to build the full video for that exact item and publish it.</span>
    </div>
    <div id="pane-items"></div>
    <div id="pane-scripts" style="display:none"></div>
    <div id="pane-approval" style="display:none"></div>
    <div id="pane-posts" style="display:none"></div>
    <div id="pane-channels" style="display:none"></div>
    <div id="pane-queue" style="display:none"></div>
    <div id="pane-niches" style="display:none"></div>
    <div id="pane-creators" style="display:none"></div>
    <div id="pane-scheduler" style="display:none"></div>
    <div id="pane-posting" style="display:none"></div>
    <div id="pane-connections" style="display:none"></div>
    <div id="pane-patterns" style="display:none"></div>
    <div id="pane-studio" style="display:none"></div>
  </section>
  <section>
    <h2>Viral alerts</h2>
    <div id="alerts"></div>
    <h2 style="margin-top:16px">Recent pipeline runs</h2>
    <div id="runs"></div>
  </section>
</main>

<div id="toast" class="toast"></div>

<script>
const state = { channels: [] };  // selected channel ids for publish

function toast(msg, kind){
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast show ' + (kind||'');
  setTimeout(() => t.className = 'toast', 3500);
}

async function j(method, url, body){
  const r = await fetch(url, {method, headers:{'Content-Type':'application/json'}, body: body?JSON.stringify(body):undefined});
  if (!r.ok) throw new Error(r.status + ' ' + await r.text());
  return r.json();
}

// ITEMS: sort/filter the stored scraped items + render per-item produce buttons.
function renderItems(){
  const items = (state.items||[]).slice();
  const sortBy = (document.getElementById('items-sort')||{}).value || 'score';
  const niche  = (document.getElementById('items-niche')||{}).value || '';
  let rows = niche ? items.filter(r => (r.niche||'') === niche) : items;
  if (sortBy === 'score')      rows.sort((a,b)=> (b.score==null?-1:b.score) - (a.score==null?-1:a.score));
  else if (sortBy === 'niche') rows.sort((a,b)=> (a.niche||'').localeCompare(b.niche||'') || ((b.score||0)-(a.score||0)));
  else                         rows.sort((a,b)=> String(b.scraped_at||'').localeCompare(String(a.scraped_at||'')));
  const pane = document.getElementById('pane-items');
  if (!rows.length){ pane.innerHTML = '<p style="color:var(--muted)">No items match. Click Run pipeline or change the filter.</p>'; return; }
  pane.innerHTML = `<table><tr><th>id</th><th>niche</th><th>src</th><th>score</th><th>status</th><th>title</th><th>produce this item</th></tr>${rows.map(r=>`<tr>
      <td class=mono>${r.id}</td><td>${r.niche||''}</td><td class=mono>${(r.source||'').slice(0,16)}</td>
      <td class=score>${r.score!=null?Number(r.score).toFixed(0):'—'}</td>
      <td><span class="status ${r.status}">${r.status}</span></td>
      <td><a href="${r.url}" target="_blank">${(r.title||'').slice(0,68)}</a></td>
      <td style="white-space:nowrap">
        <button class="mini" title="Build the video for THIS item only (no post) — review it in Needs-approval" onclick="produceItem(${r.id},false)">Produce</button>
        <button class="mini go" title="Build the video for THIS item AND post to all 5 socials" onclick="produceItem(${r.id},true)">Produce &amp; Post</button>
        <span id="pi-status-${r.id}" style="font-size:11px;color:var(--muted);margin-left:4px"></span>
      </td>
    </tr>`).join('')}</table>`;
}

async function produceItem(id, publish){
  const st = document.getElementById('pi-status-'+id);
  if (publish && !confirm('Build the full video for item '+id+' and POST it to LinkedIn, Instagram, YouTube, TikTok and X?')) return;
  if (st) st.innerHTML = '<span style="color:var(--gold)">⚙ starting…</span>';
  try {
    const r = await j('POST','/api/produce-item/'+id+'?publish='+(publish?'true':'false'));
    if (!r.ok){ if(st) st.innerHTML='<span style="color:#f66">'+(r.error||'failed')+'</span>'; toast('produce '+id+': '+(r.error||'failed'),'bad'); return; }
    toast((publish?'producing + posting ':'producing ')+'item '+id+' (renders a few min)','ok');
    pollProduceItem(id, publish);
  } catch(e){ if(st) st.innerHTML='<span style="color:#f66">error</span>'; toast('produce '+id+' error: '+e.message,'bad'); }
}

function pollProduceItem(id, publish){
  const st = document.getElementById('pi-status-'+id);
  let tries = 0;
  const tick = async () => {
    tries++;
    let s; try { s = await j('GET','/api/produce-item/status/'+id); } catch(e){ s = {state:'running'}; }
    if (st){
      if (s.state==='done'){ st.innerHTML = '<span style="color:var(--green)">✓ '+(publish?'posted':'rendered')+'</span>'; toast('item '+id+' '+(publish?'posted':'rendered'),'ok'); reload(); return; }
      if (s.state==='error'){ st.innerHTML = '<span style="color:#f66">✗ failed (see log)</span>'; toast('item '+id+' failed — see data/produce_item_jobs','bad'); return; }
      st.innerHTML = '<span style="color:var(--gold)">⚙ '+(publish?'producing+posting':'producing')+'… '+tries+'</span>';
    }
    if (tries < 300) setTimeout(tick, 5000);  // poll up to ~25 min
  };
  setTimeout(tick, 4000);
}

async function reload(){
  // Scraping toggle state (once per session)
  if (typeof _scrapingPaused !== 'undefined') initScrapingToggle();

  // Browser-platform list (once per session — cheap, doesn't change)
  if (!state.browserPlatforms) {
    try { state.browserPlatforms = await j('GET','/api/browser/platforms'); }
    catch(e) { state.browserPlatforms = []; }
  }

  // Health + channels first (everything else depends on knowing which channels exist)
  const h = await j('GET','/api/health');
  document.getElementById('h-llm').className='pill '+(h.llm?'ok':'bad');
  document.getElementById('h-llm').textContent = 'LLM: '+(h.llm?'OK':'DOWN');
  document.getElementById('h-browser').className='pill '+(h.browser_ready?'ok':'bad');
  document.getElementById('h-browser').textContent = 'Chrome: '+(h.browser_ready?'Connected':'Disconnected');
  document.getElementById('h-niches').textContent = 'niches: '+(h.niches||[]).join(', ');
  state.channels = [];  // channels via Chrome (see 🔌 Connect tab)
  document.getElementById('b-chan').textContent = '0';

  // ITEMS — store, populate the niche filter, then render via renderItems()
  // (sort by rank/niche/recency + per-item Produce / Produce & Post buttons).
  const items = await j('GET','/api/items?limit=120');
  state.items = items;
  document.getElementById('b-items').textContent = items.length;
  const itemNiches = Array.from(new Set(items.map(r=>r.niche).filter(Boolean))).sort();
  const nsel = document.getElementById('items-niche');
  if (nsel){
    const cur = nsel.value;
    nsel.innerHTML = '<option value="">all</option>' + itemNiches.map(n=>`<option value="${n}">${n}</option>`).join('');
    if (itemNiches.includes(cur)) nsel.value = cur;
  }
  renderItems();

  // SCRIPTS
  const scripts = await j('GET','/api/scripts?limit=30');
  document.getElementById('b-scripts').textContent = scripts.length;
  state.scripts = scripts;

  const renderScript = (s) => {
    const chOpts = state.channels.map(c=>`<label class=chip><input type=checkbox data-sid="${s.id}" data-cid="${c.id}" ${(c.providerIdentifier||c.identifier||'').includes('linkedin')?'checked':''}>${c.name||c.providerIdentifier||c.identifier}</label>`).join('');
    const hash = (s.hashtags||[]).map(h=>'#'+h).join(' ');
    const videoBlock = s.video_url
      ? `<video controls preload="metadata" style="margin-top:10px;max-width:320px;border-radius:6px;display:block;background:#000"><source src="${s.video_url}" type="video/mp4"></video>`
      : (s.artifacts && s.artifacts.length
          ? `<div style="margin-top:8px;padding:6px 10px;background:#0a0e11;border-radius:4px;font-size:11px;color:var(--muted)">
              <b style="color:var(--gold)">Production in progress.</b> Artifacts so far: ${s.artifacts.map(a => `<a href="${a.url}" target="_blank">${a.name}</a>`).join(', ')}
            </div>`
          : (s.status === 'producing' ? '<div style="margin-top:8px;color:var(--gold);font-size:11px">⚙ Claude is rendering the video... refresh in a moment.</div>' : ''));
    return `<div class=script-card>
      <div class=mono style="color:var(--muted);font-size:11px">Script #${s.id} · item ${s.item_id} · <b style="color:var(--teal)">${s.platform}</b> ${s.duration_sec}s · <span class="status ${s.status}">${s.status}</span>${s.video_url?' · <span style="color:var(--green)">● video ready</span>':''}</div>
      <div class=hook style="margin:6px 0 4px">${s.hook}</div>
      <div style="color:var(--text);font-size:12px">${s.body}</div>
      <div style="color:var(--muted);font-size:11px;margin-top:6px">${s.cta}</div>
      <div style="color:var(--gold);font-size:11px;margin-top:4px">${hash}</div>
      ${videoBlock}
      <div class=script-actions>
        <span style="color:var(--muted);font-size:11px;margin-right:4px">API:</span>
        ${chOpts || '<span class=chip>no channels connected</span>'}
        <span style="flex:1"></span>
        <button class="mini" onclick="publish(${s.id}, 'draft')">Draft</button>
        <button class="mini go" onclick="publish(${s.id}, 'now')">Post now</button>
        ${s.video_url ? '' : '<button class="mini" onclick="enqueueProduction('+s.id+')" title="Queue for Claude video production">+ Produce video</button>'}
      </div>
      <div class=script-actions style="margin-top:4px">
        <span style="color:var(--muted);font-size:11px;margin-right:4px" title="No OAuth — Claude drives your logged-in Chrome to post">🌐 Browser:</span>
        ${(state.browserPlatforms||[]).map(p => `<label class=chip><input type=checkbox data-sid-browser="${s.id}" data-platform="${p.key}">${p.display_name}</label>`).join('')}
        <span style="flex:1"></span>
        <button class="mini" onclick="browserPost(${s.id})" title="Queue job for Claude to post via logged-in browser">Post via browser</button>
      </div>
    </div>`;
  };
  document.getElementById('pane-scripts').innerHTML = scripts.length
    ? scripts.map(renderScript).join('')
    : '<p style="color:var(--muted)">No scripts yet.</p>';

  // APPROVAL: scripts with a rendered video that haven't been published yet
  const approvals = scripts.filter(s => s.video_url && s.status !== 'published');
  document.getElementById('b-appr').textContent = approvals.length;
  document.getElementById('pane-approval').innerHTML = approvals.length
    ? '<p style="color:var(--muted);font-size:12px;margin-bottom:10px">These scripts have a rendered video and are waiting for your approval. Click <b>Post now</b> to publish, or untick a channel to skip it.</p>' + approvals.map(renderScript).join('')
    : '<p style="color:var(--muted)">Nothing waiting for approval. When Claude finishes rendering a video (Queue tab → Done), it lands here.</p>';

  // REPORT: honest posting analytics from data/post_log.jsonl — what we posted,
  // where, when, and whether it actually landed. Replaces the old "Published"
  // tab that read an empty dir with a mismatched shape and always showed 0.
  let rep = null;
  try { rep = await j('GET','/api/report?days=30'); } catch(e) { rep = null; }
  if (rep && rep.summary) {
    const s = rep.summary;
    document.getElementById('b-posts').textContent = s.total;
    const pct = s.success_rate;
    const pctColor = pct >= 70 ? 'var(--green)' : (pct >= 45 ? 'var(--gold)' : 'var(--red)');
    const fmtWhen = (iso) => { if (!iso) return '—'; const d = new Date(iso); return isNaN(d) ? '—' : d.toLocaleString(); };
    const ago = (iso) => { if (!iso) return ''; const d = new Date(iso); if (isNaN(d)) return ''; const m = Math.floor((Date.now()-d.getTime())/60000); if (m<60) return m+'m ago'; const h = Math.floor(m/60); if (h<24) return h+'h ago'; return Math.floor(h/24)+'d ago'; };
    const sBadge = (st) => { const ok = st==='posted'; const warn = /verify|unknown|skip|cap|relogin/.test(st); const c = ok?'var(--green)':(warn?'var(--gold)':'var(--red)'); return `<span style="color:${c};font-weight:600">${st}</span>`; };
    const banner = pct < 60
      ? `<div style="background:rgba(220,80,80,.12);border:1px solid var(--red);border-radius:6px;padding:10px 12px;margin-bottom:12px;color:var(--text);font-size:13px">⚠ <b>Only ${pct}% of attempts actually posted.</b> Of ${s.total} attempts, ${s.posted} landed and ${s.failed} did not (failed / verify_failed / chrome_down / daily-cap / etc.). The buckets below show why — this is the real delivery rate, not an assumption.</div>`
      : '';
    const card = (label, val, color) => `<div style="flex:1;min-width:110px;background:#0a0e11;border:1px solid var(--border);border-radius:8px;padding:12px 14px"><div style="color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.5px">${label}</div><div style="color:${color};font-size:24px;font-weight:700;margin-top:4px">${val}</div></div>`;
    const cards = `<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px">${card('Total attempts', s.total, 'var(--text)')}${card('✓ Posted', s.posted, 'var(--green)')}${card('Success rate', pct+'%', pctColor)}${card('Verified live', s.verified, 'var(--teal)')}${card('✗ Did not land', s.failed, 'var(--red)')}</div>`;
    const bucketChips = Object.entries(s.buckets||{}).map(([k,v]) => `<span style="display:inline-block;background:var(--border);border-radius:4px;padding:2px 7px;margin:0 4px 4px 0;font-size:11px;color:${k==='posted'?'var(--green)':'var(--muted)'}">${k}: <b>${v}</b></span>`).join('');
    const platRows = (rep.by_platform||[]).map(p => `<tr><td style="padding:5px 8px;color:var(--teal);font-weight:600;text-transform:capitalize">${p.platform}</td><td style="padding:5px 8px;text-align:right">${p.attempts}</td><td style="padding:5px 8px;text-align:right;color:var(--green)">${p.posted}</td><td style="padding:5px 8px;text-align:right;color:var(--red)">${p.failed}</td><td style="padding:5px 8px;text-align:right;color:var(--teal)">${p.verified}</td><td style="padding:5px 8px;color:var(--muted);font-size:11px">${ago(p.last_post_at)}${p.last_status?' · '+p.last_status:''}</td></tr>`).join('');
    const platTable = `<h3 style="color:var(--text);font-size:13px;margin:6px 0">By platform</h3><table style="width:100%;border-collapse:collapse;font-size:12px;margin-bottom:16px"><thead><tr style="color:var(--muted);text-align:left;border-bottom:1px solid var(--border)"><th style="padding:5px 8px">Platform</th><th style="padding:5px 8px;text-align:right">Attempts</th><th style="padding:5px 8px;text-align:right">Posted</th><th style="padding:5px 8px;text-align:right">Failed</th><th style="padding:5px 8px;text-align:right">Verified</th><th style="padding:5px 8px">Last</th></tr></thead><tbody>${platRows}</tbody></table>`;
    const maxDay = Math.max(1, ...(rep.by_day||[]).map(d => d.posted + d.failed));
    const trend = (rep.by_day||[]).length ? `<h3 style="color:var(--text);font-size:13px;margin:6px 0">Last 14 days <span style="color:var(--muted);font-weight:400;font-size:11px">(green=posted, red=failed)</span></h3><div style="display:flex;align-items:flex-end;gap:4px;height:74px;margin-bottom:16px">${(rep.by_day||[]).map(d => { const tot=d.posted+d.failed; const h=Math.round(58*tot/maxDay); const gp=tot?Math.round(h*d.posted/tot):0; return `<div title="${d.day}: ${d.posted} posted / ${d.failed} failed" style="flex:1;display:flex;flex-direction:column;justify-content:flex-end;height:70px"><div style="background:var(--red);height:${h-gp}px;border-radius:2px 2px 0 0"></div><div style="background:var(--green);height:${gp}px"></div><div style="color:var(--muted);font-size:8px;text-align:center;margin-top:2px">${d.day.slice(5)}</div></div>`; }).join('')}</div>` : '';
    const recRows = (rep.recent||[]).map(r => `<tr style="border-bottom:1px solid #182029"><td style="padding:5px 8px;color:var(--muted);font-size:11px;white-space:nowrap">${fmtWhen(r.posted_at)}</td><td style="padding:5px 8px;color:var(--teal);text-transform:capitalize">${r.platform}</td><td style="padding:5px 8px;color:var(--text)">${r.title}${r.verified?' <span title="verified live" style="color:var(--teal)">✓</span>':''}</td><td style="padding:5px 8px">${sBadge(r.status)}</td><td style="padding:5px 8px">${r.url?`<a href="${r.url}" target="_blank" style="color:var(--teal)">link</a>`:''}</td></tr>`).join('');
    const recTable = `<h3 style="color:var(--text);font-size:13px;margin:6px 0">Recent activity (last ${(rep.recent||[]).length})</h3><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr style="color:var(--muted);text-align:left;border-bottom:1px solid var(--border)"><th style="padding:5px 8px">When</th><th style="padding:5px 8px">Platform</th><th style="padding:5px 8px">Title</th><th style="padding:5px 8px">Status</th><th style="padding:5px 8px"></th></tr></thead><tbody>${recRows}</tbody></table>`;
    document.getElementById('pane-posts').innerHTML = banner + cards + `<div style="margin-bottom:14px">${bucketChips}</div>` + platTable + trend + recTable;
  } else {
    document.getElementById('b-posts').textContent = '0';
    document.getElementById('pane-posts').innerHTML = '<p style="color:var(--muted)">No posting history yet, or the report failed to load. Check data/post_log.jsonl.</p>';
  }

  // CHANNELS — redirects to 🔌 Connect tab (Postiz removed; Chrome CDP is the posting layer)
  document.getElementById('pane-channels').innerHTML = `
    <p style="color:var(--muted);font-size:13px;margin:0 0 12px">
      Platform connections are now managed via the <b>🔌 Connect</b> tab.<br>
      Launch Chrome with your existing profile and connect each platform — no passwords needed.
    </p>
    <button class="mini" style="padding:6px 14px;font-size:13px" onclick="showTab('connections')">
      → Go to 🔌 Connect
    </button>`;

  // QUEUE — video production + browser jobs
  const q = await j('GET','/api/queue');
  let bjobs = {pending:[], done:[], failed:[]};
  try { bjobs = await j('GET','/api/browser/jobs'); } catch(e) {}
  const totalPending = (q.pending||0) + (q.in_progress||0) + (bjobs.pending||[]).length;
  document.getElementById('b-q').textContent = totalPending;
  const renderJobRow = (bj, kind) => `<div class=q-row>
    <span>Script #${bj.script_id}</span>
    <span style="flex:1"></span>
    ${bj.targets.map(t => `<span class=chip style="color:${t.status==='posted'?'var(--green)':(t.status==='pending'?'var(--gold)':'var(--red)')}">${t.platform}${t.result_url?`→<a href="${t.result_url}" target="_blank">live</a>`:''}: ${t.status}</span>`).join('')}
  </div>`;
  document.getElementById('pane-queue').innerHTML = `
    <h3 style="color:var(--text);font-size:13px;margin:0 0 8px">Video production (Claude CLI)</h3>
    <div class=q-row><span>Pending</span><span class=q-count>${q.pending||0}</span></div>
    <div class=q-row><span>In progress</span><span class=q-count>${q.in_progress||0}</span></div>
    <div class=q-row><span>Done</span><span class=q-count>${q.done||0}</span></div>
    <div class=q-row><span>Failed</span><span class=q-count>${q.failed||0}</span></div>
    <p style="color:var(--muted);margin-top:6px;font-size:11px">Pop next: <code>python -m contentops produce-next</code> ${(q.pending_ids||[]).length ? '(pending: '+(q.pending_ids||[]).join(', ')+')' : ''}</p>

    <h3 style="color:var(--text);font-size:13px;margin:16px 0 8px">Browser-post jobs (Claude drives Chrome)</h3>
    ${(bjobs.pending||[]).length ? '<div><b style="color:var(--gold);font-size:11px">Pending (' + bjobs.pending.length + ')</b>' + bjobs.pending.map(bj => renderJobRow(bj, 'pending')).join('') + '</div>' : ''}
    ${(bjobs.done||[]).length ? '<div style="margin-top:8px"><b style="color:var(--green);font-size:11px">Done (' + bjobs.done.length + ')</b>' + bjobs.done.map(bj => renderJobRow(bj, 'done')).join('') + '</div>' : ''}
    ${(bjobs.failed||[]).length ? '<div style="margin-top:8px"><b style="color:var(--red);font-size:11px">Failed (' + bjobs.failed.length + ')</b>' + bjobs.failed.map(bj => renderJobRow(bj, 'failed')).join('') + '</div>' : ''}
    ${!(bjobs.pending||[]).length && !(bjobs.done||[]).length && !(bjobs.failed||[]).length ? '<p style="color:var(--muted);font-size:11px">No browser-post jobs yet. Use 🌐 Browser: [platform] on any Script card to queue one.</p>' : ''}
    <p style="color:var(--muted);margin-top:6px;font-size:11px">The browser worker picks these up every ~15s and drives your logged-in Chrome via the extension. Start it with: <code>scripts\\\\browser-post-worker.ps1</code></p>`;

  // NICHES (editable: auto-publish toggle + scrape interval + target channels)
  const niches = await j('GET','/api/niches');
  document.getElementById('b-niche').textContent = Object.keys(niches||{}).length;
  document.getElementById('pane-niches').innerHTML = Object.keys(niches||{}).length
    ? '<p style="color:var(--muted);font-size:12px;margin-bottom:10px">Toggle <b>Auto-publish</b> to ship scripts straight to your Chrome browser when their video is rendered (skips approval). Set <b>Scrape interval</b> (minutes) to schedule the pipeline.</p>' +
      Object.entries(niches).map(([k,v]) => {
        const auto = !!v.auto_publish;
        const interval = v.scrape_interval_minutes || 60;
        const targets = v.target_channels || [];
        const threshold = v.viral_threshold || 70;
        const chChips = state.channels.map(c => {
          const cid = c.id; const on = targets.includes(cid);
          return `<label class="chip ${on?'sel':''}"><input type=checkbox data-niche-targets="${k}" data-cid="${cid}" ${on?'checked':''}>${c.name||c.identifier}</label>`;
        }).join('');
        return `<div class=script-card>
          <div class=hook>${k}</div>
          <div class=mono style="color:var(--muted);font-size:11px;margin-top:4px">sources: ${(v.sources||[]).length} · keywords: ${(v.keywords||[]).length}</div>
          <div style="display:grid;grid-template-columns:auto auto 1fr;gap:12px;margin-top:10px;align-items:center">
            <label class="chip ${auto?'sel':''}"><input type=checkbox data-niche-auto="${k}" ${auto?'checked':''}> Auto-publish</label>
            <label class=chip>Interval: <input type=number data-niche-interval="${k}" value="${interval}" min="15" max="1440" style="width:60px;margin-left:6px;background:transparent;border:none;color:var(--gold);font-family:var(--mono)">m</label>
            <label class=chip>Viral threshold: <input type=number data-niche-threshold="${k}" value="${threshold}" min="50" max="100" style="width:50px;margin-left:6px;background:transparent;border:none;color:var(--gold);font-family:var(--mono)"></label>
          </div>
          <div style="margin-top:8px;font-size:11px;color:var(--muted)">Target channels (for auto-publish):</div>
          <div style="margin-top:4px">${chChips || '<span class=chip>no channels connected</span>'}</div>
          <div class=script-actions>
            <span style="flex:1"></span>
            <button class="mini go" onclick="saveNiche('${k}')">Save</button>
            <button class="mini" onclick="scrapeOneNiche('${k}')" title="Scrape this niche now">Scrape now</button>
          </div>
        </div>`;
      }).join('')
    : '<p style="color:var(--muted)">No niches configured.</p>';

  // CREATORS (watchlist — add / remove / detail)
  let creators = [];
  try { creators = await j('GET','/api/creators'); } catch(e) { creators = []; }
  document.getElementById('b-creators').textContent = creators.length;
  const niches_keys = Object.keys(niches||{});
  document.getElementById('pane-creators').innerHTML = `
    <p style="color:var(--muted);font-size:12px;margin-bottom:10px">Add creators whose style + posts you want to learn from. Each creator is scraped via YouTube RSS (feed pull) or Instagram/TikTok harvesters. The LLM extracts a <b>pattern</b> per video: hook archetype, pacing, CTA style, emotional arc — stored under Patterns for script generation.</p>
    <div class=script-card style="border:1px dashed var(--gold)">
      <div class=hook>+ Add a creator to watch</div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px">
        <input id=ac-name placeholder="Name (required)" style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
        <input id=ac-handle placeholder="Handle (e.g. @AlexHormozi)" style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
        <select id=ac-platform style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
          <option value=youtube>YouTube</option>
          <option value=instagram>Instagram</option>
          <option value=tiktok>TikTok</option>
          <option value=x>X/Twitter</option>
        </select>
        <input id=ac-channel placeholder="YouTube channel_id (UC...)" style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
        <input id=ac-lane placeholder="Lane (e.g. ai_news_digest)" style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
        <input id=ac-niches placeholder="Niches (comma sep: AI,cybersecurity)" style="padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
      </div>
      <input id=ac-notes placeholder="Notes (what makes their style unique)" style="width:100%;margin-top:8px;padding:6px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text)">
      <div class=script-actions>
        <span style="flex:1"></span>
        <button class="mini go" onclick="addCreator()">+ Add Creator</button>
      </div>
    </div>
    <h3 style="color:var(--text);font-size:13px;margin:16px 0 8px">Watched creators (${creators.length})</h3>
    ${creators.length
      ? creators.map(c=>`<div class=script-card>
          <div style="display:flex;align-items:center;gap:8px">
            <span class=prov style="background:var(--border);color:var(--teal);padding:3px 8px;border-radius:4px;font-size:10px;font-weight:600;text-transform:uppercase">${c.platform||'youtube'}</span>
            <div class=hook>${c.name}</div>
            <span style="flex:1"></span>
            <span class=mono style="color:var(--muted);font-size:11px">${c.handle||''}</span>
          </div>
          <div style="margin-top:6px;font-size:12px">${c.lane?('Lane: <b style=\"color:var(--gold)\">'+c.lane+'</b> · '):''}Niches: ${(c.niches||[]).map(n=>'<span class=chip>'+n+'</span>').join('')}</div>
          ${c.notes?'<div style="margin-top:6px;color:var(--muted);font-size:12px">'+c.notes+'</div>':''}
          <div class=script-actions>
            <span style="flex:1"></span>
            <button class="mini" onclick="viewCreator('${c.name.replace(/'/g,'\\\\\\'')}')">Analyze</button>
            <button class="mini warn" onclick="removeCreator('${c.name.replace(/'/g,'\\\\\\'')}','${c.platform||'youtube'}')">Remove</button>
          </div>
          <div id="creator-detail-${c.name.replace(/[^a-z0-9]/gi,'_')}" style="display:none;margin-top:10px;padding:10px;background:#0a0e11;border-radius:4px"></div>
        </div>`).join('')
      : '<p style="color:var(--muted)">No creators yet. Add one above.</p>'}`;

  // PATTERNS
  const patterns = await j('GET','/api/patterns?limit=10');
  document.getElementById('pane-patterns').innerHTML = patterns.length
    ? patterns.map(p=>`<div class=script-card>
        <div class=mono style="color:var(--muted);font-size:11px">${p.creator} · <a href="${p.url}" target="_blank">${p.title.slice(0,60)}</a></div>
        <pre>${JSON.stringify(p.pattern,null,2)}</pre>
      </div>`).join('')
    : '<p style="color:var(--muted)">No patterns yet. Click Refresh influencers.</p>';

  // ALERTS
  const alerts = await j('GET','/api/alerts?limit=10');
  document.getElementById('alerts').innerHTML = alerts.length
    ? alerts.map(a=>`<div class=alert><span class=k>${a.kind}</span>${(a.payload.title||a.payload.normalized||'?').slice(0,90)}</div>`).join('')
    : '<p style="color:var(--muted)">No alerts.</p>';

  // RUNS
  const runs = await j('GET','/api/runs?limit=8');
  document.getElementById('runs').innerHTML = runs.length
    ? runs.reverse().map(r=>{
        const errs = (r.errors||[]).length;
        return `<div class=run-line>${r.started_at} · scraped ${Object.values(r.scraped||{}).reduce((a,b)=>a+b,0)} · scripts ${Object.values(r.scripts_generated||{}).reduce((a,b)=>a+b,0)} · alerts ${(r.alerts_fired||[]).length} · <span class="${errs?'err':'ok'}">${errs?'errors: '+errs:'ok'}</span></div>`;
      }).join('')
    : '<p style="color:var(--muted)">No runs logged.</p>';

  // SCHEDULER — background worker status + viral queue + registered plugins
  try {
    const [sstatus, plugins, vq] = await Promise.all([
      j('GET','/api/scheduler/status'),
      j('GET','/api/scheduler/plugins'),
      j('GET','/api/viral-queue'),
    ]);
    document.getElementById('b-sched').textContent = (vq||[]).length;

    // ── Master toggle state ──────────────────────────────────────────────────
    const isPaused = _scrapingPaused;

    // ── Per-niche cards ──────────────────────────────────────────────────────
    const niches = await j('GET','/api/niches').catch(()=>({}));
    const INTERVALS = [
      {label:'Off (paused)', value:0},
      {label:'1 hr',  value:60},
      {label:'3 hr',  value:180},
      {label:'6 hr',  value:360},
      {label:'12 hr', value:720},
      {label:'24 hr', value:1440},
      {label:'Custom…', value:-1},
    ];

    const nicheCards = Object.entries(niches||{}).map(([name, cfg])=>{
      const interval = cfg.scrape_interval_minutes ?? 360;
      const enabled  = interval > 0;
      const job = (sstatus.jobs||[]).find(j=>j.id===`niche:${name}`);
      const last = sstatus.last_runs?.[name];

      // Next-run countdown
      let nextLabel = '—';
      if(job && job.next_run_time && !isPaused && enabled){
        const diffMs = new Date(job.next_run_time) - Date.now();
        if(diffMs > 0){
          const h = Math.floor(diffMs/3600000);
          const m = Math.floor((diffMs%3600000)/60000);
          nextLabel = h>0 ? `${h}h ${m}m` : `${m}m`;
        } else { nextLabel = 'running…'; }
      } else if(isPaused){ nextLabel = 'paused'; }

      const intervalOpts = INTERVALS.map(opt=>{
        const sel = opt.value===interval ? 'selected' : '';
        return `<option value="${opt.value}" ${sel}>${opt.label}</option>`;
      }).join('');

      const lastSummary = last
        ? `<span class=mono style="font-size:10px;color:var(--muted)">
             last: fetched ${last.items_fetched} · inserted ${last.items_inserted} · viral ${last.viral_queued}
             ${last.errors?.length ? '<span style="color:var(--red)"> · '+last.errors.length+' err(s)</span>' : ''}
             · ${last.duration_s}s ago
           </span>`
        : '<span style="color:var(--muted);font-size:10px">never run</span>';

      return `<div class=script-card style="border-left:3px solid ${enabled&&!isPaused?'var(--teal)':'var(--border)'}">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <div class=hook style="min-width:120px">${name}</div>

          <label style="display:flex;align-items:center;gap:5px;cursor:pointer;font-size:12px">
            <input type=checkbox id="sch-en-${name}" ${enabled?'checked':''}
              onchange="setNicheEnabled('${name}',this.checked)"
              style="accent-color:var(--teal);width:14px;height:14px">
            <span style="color:${enabled?'var(--teal)':'var(--muted)'}">${enabled?'enabled':'disabled'}</span>
          </label>

          <select id="sch-int-${name}" style="padding:3px 8px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text);font-size:12px"
            onchange="setNicheInterval('${name}',this.value)">
            ${intervalOpts}
          </select>

          <span style="color:var(--muted);font-size:11px">next: <b style="color:${nextLabel==='paused'?'var(--gold)':'var(--text)'}">${nextLabel}</b></span>
          <span style="flex:1"></span>
          <button class="mini go" onclick="runNicheNow('${name}')">▶ Run now</button>
        </div>
        <div style="margin-top:6px">${lastSummary}</div>
      </div>`;
    }).join('') || '<p style="color:var(--muted);font-size:12px">No niches configured. Add a niche in niches.yaml.</p>';

    // ── Viral queue ──────────────────────────────────────────────────────────
    const vqHtml = (vq||[]).length
      ? (vq||[]).map(v=>`<div class=alert><span class=k>${v.niche}</span>score ${Math.round((v.score||0)*10)/10} · <a href="${v.url}" target="_blank">${(v.title||'').slice(0,80)}</a></div>`).join('')
      : '<p style="color:var(--muted);font-size:11px">Queue is empty — no items have crossed the viral threshold yet.</p>';

    const pluginsHtml = (plugins||[]).map(p=>`<span class=chip>${p.type}${p.requires_auth?' 🔑':''}</span>`).join(' ');

    document.getElementById('pane-scheduler').innerHTML = `
      <!-- ── Master controls ── -->
      <div class=script-card style="border-color:${isPaused?'var(--gold)':'var(--green)'}">
        <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
          <div>
            <div style="font-weight:600;font-size:13px;margin-bottom:3px">
              ${isPaused
                ? '<span style="color:var(--gold)">⏸ Scraping paused</span>'
                : '<span style="color:var(--green)">▶ Scraping active</span>'}
            </div>
            <div style="color:var(--muted);font-size:11px">
              ${isPaused
                ? 'No scrape jobs will run. Click Resume to start the schedule.'
                : 'Scrapers run on the intervals set per niche below. Stops automatically when the dashboard closes.'}
            </div>
          </div>
          <span style="flex:1"></span>
          ${isPaused
            ? '<button class="mini go" onclick="toggleScraping()">▶ Resume scraping</button>'
            : '<button class="mini warn" onclick="toggleScraping()">⏸ Pause all scraping</button>'}
        </div>
        <div style="margin-top:8px;display:flex;gap:8px;align-items:center;font-size:11px;color:var(--muted)">
          <span>Scraping only runs while this dashboard is open — no background daemon.</span>
          <span style="flex:1"></span>
          <button class="mini" onclick="reloadScheduler()">⟳ Reload</button>
        </div>
      </div>

      <!-- ── Per-niche jobs ── -->
      <h3 style="color:var(--text);font-size:13px;margin:16px 0 8px">
        Niche schedules
        <span style="font-weight:normal;color:var(--muted);font-size:11px"> — changes save immediately</span>
      </h3>
      ${nicheCards}

      <!-- ── Viral queue ── -->
      <h3 style="color:var(--text);font-size:13px;margin:16px 0 8px">
        Viral queue <span style="font-weight:normal;font-size:11px;color:var(--muted)">(items above threshold waiting for video render)</span>
      </h3>
      ${vqHtml}

      <!-- ── Available plugins ── -->
      <div style="margin-top:14px;padding:8px 10px;background:#0a0e11;border-radius:5px;border:1px solid var(--border)">
        <span style="color:var(--muted);font-size:10px">Available scraper plugins: </span>${pluginsHtml}
      </div>
    `;
  } catch (ex) {
    document.getElementById('pane-scheduler').innerHTML = '<p class=err>scheduler status failed: ' + ex + '</p>';
  }
}

function showTab(name){
  for(const t of ['items','scripts','approval','posts','channels','queue','niches','creators','scheduler','posting','connections','patterns','studio']){
    document.getElementById('pane-'+t).style.display = (t===name?'':'none');
  }
  for(const el of document.querySelectorAll('.tab')) el.classList.remove('active');
  const tabEl = document.querySelector(`.tab[data-tab="${name}"]`);
  if(tabEl) tabEl.classList.add('active');
  if(name==='connections') loadConnections();
  if(name==='studio')      loadStudio();
  if(name==='posting')     loadPosting();
}

// ─── Posting tab (2026-06-13) — today's auto-publish plan + social kill switch ─
// Isolated, self-contained (its own pane + render fn) so it can never brick the
// rest of the dashboard JS. Surfaces data/post_schedule.json: see each slot's
// time/topic/platforms/status, shift a time, regenerate, dry-run or Fire-now a
// slot, and flip the social kill switch. Backed by /api/post-schedule routes.
async function loadPosting(){
  const pane = document.getElementById('pane-posting');
  try {
    const r = await fetch('/api/post-schedule');
    const d = await r.json();
    const plan = d.plan || {};
    const slots = plan.slots || [];
    const ks = d.kill_switch || {on:false};
    const chrome = d.chrome || {connected:false};
    const defSlots = (d.default_slots||[]).join(', ');

    const ksBanner = ks.on
      ? `<div class="script-card" style="border-color:var(--red)">
           <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
             <div style="min-width:240px">
               <div style="font-weight:600;color:var(--red);font-size:13px">⛔ Live posting HALTED — social kill switch is ON</div>
               <div style="color:var(--muted);font-size:11px;margin-top:3px;white-space:pre-wrap">${(ks.reason||'').replace(/</g,'&lt;')}</div>
               <div style="color:var(--muted);font-size:11px;margin-top:4px">Scheduled slots are HELD (kept pending, not lost) — nothing posts until you lift this.</div>
             </div>
             <span style="flex:1"></span>
             <button class="mini go" onclick="toggleKillSwitch(false)">▶ Lift halt — enable posting</button>
           </div>
         </div>`
      : `<div class="script-card" style="border-color:var(--green)">
           <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
             <div style="min-width:240px">
               <div style="font-weight:600;color:var(--green);font-size:13px">▶ Live posting ENABLED</div>
               <div style="color:var(--muted);font-size:11px;margin-top:3px">Scheduled slots will post at their times. Click STOP to halt everything instantly.</div>
             </div>
             <span style="flex:1"></span>
             <button class="mini warn" onclick="toggleKillSwitch(true)">⛔ Emergency stop posting</button>
           </div>
         </div>`;

    const chromeBanner = `<div style="margin:8px 0;font-size:11px;color:var(--muted)">
        Posting browser: <b style="color:${chrome.connected?'var(--green)':'var(--red)'}">${chrome.connected?'Connected (CDP '+chrome.port+')':'Disconnected'}</b>
        ${chrome.connected?'':' — open the <a href="#" onclick="showTab(\\'connections\\');return false">Connect</a> tab and launch Chrome before posting'}
      </div>`;

    const statusColor = {posted:'var(--green)', failed:'var(--red)', posting:'var(--gold)', pending:'var(--muted)'};
    const rows = slots.length ? slots.map(s=>{
      // rc=2 IS the kill-switch return code: a "failed rc=2" slot while the
      // switch is on was really HELD, not a real failure — label it honestly.
      const held = ks.on && (s.status==='pending' || !s.status || (s.status==='failed' && s.return_code===2));
      const stTxt = held ? 'HELD (kill switch)'
                 : (s.status||'pending') + (s.status==='posted' && s.posted_count!=null ? ' ('+s.posted_count+')' : '');
      const stCol = held ? 'var(--gold)' : (statusColor[s.status] || 'var(--muted)');
      const plats = (s.platforms||[]).join(', ');
      return `<tr>
        <td><input value="${s.time}" onchange="editSlotTime('${s.time}', this.value)"
              style="width:52px;background:#0a0e11;border:1px solid var(--border);border-radius:4px;color:var(--text);font-family:var(--mono);font-size:11px;padding:2px 4px"></td>
        <td>${(s.topic||s.render_id||'').replace(/</g,'&lt;')}<div style="color:var(--muted);font-size:10px">${s.lane||''}${s.score!=null?' · score '+Math.round(s.score):''}</div></td>
        <td class="mono">${plats}</td>
        <td><span style="color:${stCol};font-weight:600">${stTxt}</span>${!held && s.status==='failed' && s.return_code!=null ? '<div style="color:var(--muted);font-size:10px">rc='+s.return_code+'</div>' : ''}</td>
        <td style="white-space:nowrap">
          <button class="mini" onclick="firePost('${s.time}', true)" title="Preflight — no posting">Dry-run</button>
          <button class="mini go" onclick="firePost('${s.time}', false)" title="Post this slot now (operator override)">▶ Fire now</button>
        </td>
      </tr>`;
    }).join('') : `<tr><td colspan="5" style="color:var(--muted);padding:10px">No slots in today's plan. Only APPROVED renders are scheduled — approve renders in <a href="#" onclick="showTab('approval');return false">Needs approval</a>, then click Regenerate.</td></tr>`;

    pane.innerHTML = `
      ${ksBanner}
      ${chromeBanner}
      <div style="display:flex;align-items:center;gap:10px;margin:10px 0 6px;flex-wrap:wrap">
        <h3 style="color:var(--text);font-size:13px;margin:0">Today's post plan
          <span style="font-weight:normal;color:var(--muted);font-size:11px"> — ${plan.for_date||'no date'} · ${slots.length} slot${slots.length===1?'':'s'}</span>
        </h3>
        <span style="flex:1"></span>
        <button class="mini" onclick="regenPlan()" title="Rebuild today's plan from approved renders">⟳ Regenerate</button>
        <button class="mini" onclick="loadPosting()">↻ Refresh</button>
      </div>
      <table>
        <thead><tr><th>Time</th><th>Topic</th><th>Platforms</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div style="margin-top:12px;padding:8px 10px;background:#0a0e11;border-radius:5px;border:1px solid var(--border);font-size:11px;color:var(--muted)">
        <b style="color:var(--text)">Recommended times</b> (EDT): ${defSlots||'09:00, 13:00, 18:00'} — morning commute, lunch, evening peak for AI/tech audiences.
        Slots fire automatically via Windows Task Scheduler; edit a time above to shift today's slot, or change the defaults in <span class="mono">contentops/optimal_times.py</span>.
        Only <b style="color:var(--text)">approved</b> renders are ever scheduled — unapproved content never auto-posts.
      </div>`;
    const badge = document.getElementById('b-posting');
    if(badge) badge.textContent = slots.length;
  } catch(ex){
    pane.innerHTML = '<p class=err>post schedule failed: '+ex+'</p>';
  }
}

async function toggleKillSwitch(on){
  const msg = on
    ? 'Turn ON the social kill switch?\\n\\nThis HALTS all live posting immediately. Scheduled slots are held (not lost).'
    : 'Lift the social kill switch?\\n\\nThis RE-ENABLES live posting — scheduled slots will post at their times and Fire-now will publish for real.';
  if(!confirm(msg)) return;
  try {
    const r = await fetch('/api/kill-switch', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({on})});
    const d = await r.json();
    if(d.ok) toast(on?'Posting halted (kill switch ON)':'Posting enabled (kill switch lifted)', 'ok');
    else toast('Kill switch failed: '+(d.error||'?'), 'err');
  } catch(e){ toast('Kill switch failed: '+e, 'err'); }
  loadPosting();
}

async function firePost(time, dry){
  if(!dry && !confirm(`Fire slot ${time} now?\\n\\nThis publishes the slot's video to its platforms for real (operator override). The social kill switch still applies.`)) return;
  toast((dry?'Dry-run ':'Firing ')+time+'…', 'ok');
  try {
    const r = await fetch('/api/post-schedule/fire', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({time, dry_run:dry, force:!dry})});
    const d = await r.json();
    if(dry) alert('Dry-run '+time+' (rc='+d.return_code+'):\\n\\n'+(d.output||'(no output)'));
    else toast(d.ok?('Fired '+time+' — status will update'):('Fire failed: '+(d.error||'?')), d.ok?'ok':'err');
  } catch(e){ toast('Fire failed: '+e, 'err'); }
  loadPosting();
}

async function editSlotTime(oldT, newT){
  if(oldT===newT) return;
  try {
    const r = await fetch('/api/post-schedule/slot-time', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({time:oldT, new_time:newT})});
    const d = await r.json();
    toast(d.ok?('Slot moved to '+newT):('Edit failed: '+(d.error||'?')), d.ok?'ok':'err');
  } catch(e){ toast('Edit failed: '+e, 'err'); }
  loadPosting();
}

async function regenPlan(){
  if(!confirm('Rebuild today\\'s plan from currently-approved renders?\\n\\nThis replaces the current plan (manual time edits will be lost).')) return;
  toast('Regenerating plan…', 'ok');
  try {
    const r = await fetch('/api/post-schedule/regenerate', {method:'POST'});
    const d = await r.json();
    toast(d.ok?'Plan regenerated':('Regenerate failed: '+(d.stderr||d.error||'?')), d.ok?'ok':'err');
  } catch(e){ toast('Regenerate failed: '+e, 'err'); }
  loadPosting();
}

// ─── Remotion Studio + renders gallery (multi-select + delete — 2026-05-28) ──
// Operator: "in studio i should be able to select and delete them which is
// delete the whole folder."  Each card has a checkbox; bulk-delete bar shows
// "Delete selected (N)" once any are picked; delete hits /api/renders/{id}
// which removes the entire data/renders/<id>/ tree.
let _studioSelected = new Set();

function _toggleRenderSel(id){
  if(_studioSelected.has(id)) _studioSelected.delete(id);
  else _studioSelected.add(id);
  _refreshStudioBulkBar();
}

function _refreshStudioBulkBar(){
  const bar = document.getElementById('studio-bulk-bar');
  if(!bar) return;
  if(_studioSelected.size === 0){ bar.style.display='none'; return; }
  bar.style.display='flex';
  bar.querySelector('.n').textContent = _studioSelected.size;
}

async function deleteSelectedRenders(){
  if(_studioSelected.size === 0) return;
  const ids = [..._studioSelected];
  if(!confirm(`Delete ${ids.length} render folder${ids.length===1?'':'s'}?\\n\\nThis removes the ENTIRE data/renders/<id>/ directory (mp4, cover, manifest, audio, all of it). Cannot be undone.`)) return;
  try {
    const r = await fetch('/api/renders/delete-bulk', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({render_ids: ids})
    });
    const d = await r.json();
    if(d.ok){
      toast(`Deleted ${d.deleted_count}/${d.total} render${d.total===1?'':'s'}`, 'ok');
      _studioSelected.clear();
      loadStudio();
    } else {
      toast('Bulk delete failed: ' + (d.error||'?'), 'err');
    }
  } catch(e){ toast('Bulk delete failed: '+e, 'err'); }
}

async function deleteOneRender(id){
  if(!confirm(`Delete render folder ${id}?\\n\\nThis removes the entire data/renders/${id}/ tree.`)) return;
  try {
    const r = await fetch('/api/renders/' + encodeURIComponent(id), {method:'DELETE'});
    const d = await r.json();
    if(d.ok){
      toast('Deleted ' + id, 'ok');
      _studioSelected.delete(id);
      loadStudio();
    } else {
      toast('Delete failed: ' + (d.error||'?'), 'err');
    }
  } catch(e){ toast('Delete failed: '+e, 'err'); }
}

async function loadStudio(){
  const pane = document.getElementById('pane-studio');
  pane.innerHTML = '<p style="color:var(--muted)">Loading studio + renders…</p>';
  let status = {running:false}, renders = {renders:[]};
  try { status = await (await fetch('/api/remotion/status')).json(); } catch(e){}
  try { renders = await (await fetch('/api/renders/list?limit=48')).json(); } catch(e){}
  const studioUrl = (status && status.url) || 'http://127.0.0.1:3000';
  const rs = renders.renders || [];
  document.getElementById('b-studio').textContent = rs.length;
  const cards = rs.map(r => {
    const checked = _studioSelected.has(r.render_id) ? 'checked' : '';
    const thumb = r.thumb_url ? `<img src="${r.thumb_url}" style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px;background:#0a0e11">` :
      `<div style="aspect-ratio:1;background:#0a0e11;border-radius:6px;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:11px">no thumb</div>`;
    const qa = r.qa_decision ? `<span class="status ${r.qa_decision==='auto_pass'?'published':r.qa_decision==='human_review'?'queued':'failed'}">${r.qa_decision} ${r.qa_score??''}</span>` : '';
    const engine = r.engine ? `<span class="chip" style="margin-top:2px">${r.engine}</span>` : '';
    const lane = r.lane ? `<span class="chip sel">${r.lane}</span>` : '';
    const topic = (r.topic || r.render_id).slice(0, 80);
    const safeId = r.render_id.replace(/'/g, "\\'");
    return `<div style="background:#141a21;border:1px solid var(--border);border-radius:8px;padding:10px;display:flex;flex-direction:column;gap:6px;position:relative">
      <label style="position:absolute;top:6px;left:6px;background:rgba(0,0,0,0.65);border-radius:4px;padding:3px 6px;font-size:11px;color:var(--text);cursor:pointer;z-index:2">
        <input type="checkbox" ${checked} onchange="_toggleRenderSel('${safeId}')" style="vertical-align:middle;margin-right:4px"> select
      </label>
      <a href="${r.final_mp4_url}" target="_blank" title="Open MP4">${thumb}</a>
      <div style="font-size:11px;color:var(--text)">${topic}</div>
      <div style="font-size:10px;color:var(--muted);font-family:var(--mono)">${r.render_id}</div>
      <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center">${lane}${engine}${qa}<span style="margin-left:auto;font-size:10px;color:var(--muted)">${r.size_mb}MB</span></div>
      <button class="mini warn" onclick="deleteOneRender('${safeId}')" style="margin-top:4px;font-size:10px">🗑 Delete folder</button>
    </div>`;
  }).join('');
  pane.innerHTML = `
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:14px;flex-wrap:wrap">
      <div style="font-size:13px;font-weight:600">Remotion Studio</div>
      <span class="pill ${status.running?'ok':'bad'}">${status.running?'running':'stopped'}</span>
      ${status.running
        ? `<a href="${studioUrl}" target="_blank" class="mini go" style="text-decoration:none">Open Studio ↗</a>`
        : `<button class="mini go" onclick="startStudio()">▶ Start Studio</button>`}
      <span style="color:var(--muted);font-size:11px">${studioUrl}</span>
      <button class="mini" onclick="loadStudio()" style="margin-left:auto">Refresh</button>
    </div>
    <div id="studio-bulk-bar" style="display:none;margin-bottom:12px;padding:10px;background:#2a1a1a;border:1px solid var(--red);border-radius:6px;gap:8px;align-items:center;flex-wrap:wrap">
      <span style="color:var(--red);font-weight:600">🗑 <span class="n">0</span> selected</span>
      <button class="mini warn" onclick="deleteSelectedRenders()">Delete selected folders</button>
      <button class="mini" onclick="_studioSelected.clear(); loadStudio();">Clear selection</button>
    </div>
    <div style="font-size:11px;color:var(--muted);margin-bottom:10px">
      Tip: Studio lets you preview <b>NewsRecapVideo</b>, <b>DiagramExplainerVideo</b>,
      and the <b>Cover9x16/1x1/16x9</b> stills without burning render time. Scrub
      the timeline, edit defaultProps live, export frames. Use it to validate the
      visual BEFORE running the full pipeline.
    </div>
    <h2>Recent renders <span class="chip">${rs.length}</span></h2>
    <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px">${cards || '<p style="color:var(--muted)">No renders yet. Run <code>python scripts/make_news_video.py --topic "..."</code> or <code>python scripts/make_diagram_video.py --topic "..."</code> to make one.</p>'}</div>
  `;
  _refreshStudioBulkBar();
}

async function startStudio(){
  toast('Starting Remotion Studio (npx warm-up ~10s)…', 'ok');
  try {
    const r = await fetch('/api/remotion/start', {method:'POST'});
    const j = await r.json();
    toast(`Studio: ${j.status}`, j.status==='already_running' || j.status==='started' ? 'ok' : 'err');
    setTimeout(loadStudio, 1500);
  } catch(e) { toast('Failed to start Studio: '+e, 'err'); }
}

// ─── Chrome / Platform Connections ────────────────────────────────────────────
const SOCIAL_PLATFORMS = ['x','instagram','linkedin','tiktok','youtube-studio','threads','bluesky'];

async function loadConnections(){
  const pane = document.getElementById('pane-connections');
  pane.innerHTML = '<p style="color:var(--muted)">Checking ContentOps Chrome…</p>';
  let chromeStatus = {connected: false};
  try { chromeStatus = await j('GET','/api/chrome/status'); } catch(e){}

  const connected = chromeStatus.connected;
  const platRows = SOCIAL_PLATFORMS.map(p=>`
    <div class=channel id="plat-row-${p}">
      <span class=prov style="min-width:120px">${p}</span>
      <div style="flex:1"><span class="status" id="plat-status-${p}">${connected?'checking…':'chrome offline'}</span></div>
      <button class="mini" onclick="openTab('${p}')">Open Tab</button>
    </div>`).join('');

  pane.innerHTML = `
    <div class=script-card style="border-color:${connected?'var(--green)':'var(--gold)'}">
      <div class=hook style="margin-bottom:8px">
        ContentOps Chrome
        ${connected
          ? '<span style="color:var(--green);font-weight:normal;font-size:12px">● Running on port ${chromeStatus.port||9222}</span>'
          : '<span style="color:var(--gold);font-weight:normal;font-size:12px">● Not running</span>'}
      </div>
      <p style="color:var(--muted);font-size:12px;margin:0 0 10px">
        ContentOps uses its <b>own dedicated Chrome window</b> (separate from your regular Chrome,
        so both can run at the same time). Sessions are saved in
        <code>browser-profiles/master/</code> and persist across restarts.<br><br>
        <b>First run:</b> Click <b>Open All Platform Tabs</b> — Chrome opens, log in to each tab once.<br>
        <b>After that:</b> Sessions auto-load. Just click Open All Tabs to reconnect.
      </p>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        ${connected
          ? `<button class="mini go" onclick="openAllTabs()">🌐 Open All Platform Tabs</button>
             <button class="mini" onclick="checkAllLogins()">Check Login Status</button>`
          : `<button class="mini go" onclick="launchAndOpenTabs()">🚀 Launch Chrome + Open All Tabs</button>`}
      </div>
      ${connected
        ? '<div style="margin-top:8px;color:var(--green);font-size:11px">Chrome is live. Playwright can control it via CDP on port '+(chromeStatus.port||9222)+'.</div>'
        : '<div style="margin-top:8px;color:var(--muted);font-size:11px">Chrome will open in its own window. Log in to each platform once — sessions are saved permanently.</div>'}
    </div>

    <h3 style="color:var(--text);font-size:13px;margin:16px 0 8px">Platform Sessions</h3>
    <div id="platform-status-list">${platRows}</div>

    <div style="margin-top:16px;padding:10px;background:#0a0e11;border-radius:6px;border:1px solid var(--border)">
      <div style="color:var(--muted);font-size:11px;line-height:1.6">
        <b style="color:var(--text)">How it works:</b><br>
        1. ContentOps Chrome opens at <code>browser-profiles/master/</code><br>
        2. One tab per platform — log in once, sessions persist forever<br>
        3. Playwright connects via CDP on port ${chromeStatus.port||9222} to automate posting<br>
        4. Your regular Chrome is unaffected (different profile dir)
      </div>
    </div>
  `;

  // Auto-check login status if Chrome is running
  if(connected) {
    setTimeout(checkAllLogins, 500);
  }
}

async function launchAndOpenTabs(){
  toast('Launching ContentOps Chrome…', 'ok');
  try {
    const r = await j('POST','/api/chrome/launch');
    if(!r.ok){ toast('Chrome launch failed: '+r.message,'err'); return; }
    toast('Chrome launched — opening platform tabs…', 'ok');
    await openAllTabs();
  } catch(e){ toast('Launch failed: '+e.message,'err'); }
}

async function openAllTabs(){
  toast('Opening all platform tabs in ContentOps Chrome…', 'ok');
  document.querySelectorAll('[id^="plat-status-"]').forEach(el=>{
    el.textContent = 'opening…'; el.style.color = 'var(--gold)';
  });
  try {
    const r = await j('POST','/api/chrome/open-tabs');
    if(r.results){
      for(const [plat, status] of Object.entries(r.results)){
        const el = document.getElementById('plat-status-'+plat);
        if(!el) continue;
        if(status==='logged_in'){ el.textContent='● logged in'; el.style.color='var(--green)'; }
        else if(status==='tab_opened'){ el.textContent='○ tab open — sign in'; el.style.color='var(--gold)'; }
        else{ el.textContent='error'; el.style.color='var(--red)'; }
      }
    }
    const n = (r.logged_in||[]).length;
    const need = (r.needs_login||[]).length;
    toast(`Tabs opened — ${n} logged in, ${need} need sign-in`, n>0?'ok':'ok');
    setTimeout(loadConnections, 2000);
  } catch(e){ toast('Tab open failed: '+e.message,'err'); }
}

async function openTab(platform){
  const el = document.getElementById('plat-status-'+platform);
  if(el){ el.textContent='opening…'; el.style.color='var(--gold)'; }
  try {
    const r = await j('POST','/api/chrome/open-tabs', {platforms:[platform]});
    const status = (r.results||{})[platform] || 'unknown';
    if(el){
      if(status==='logged_in'){ el.textContent='● logged in'; el.style.color='var(--green)'; }
      else if(status==='tab_opened'){ el.textContent='○ tab open — sign in'; el.style.color='var(--gold)'; }
      else{ el.textContent=status; el.style.color='var(--red)'; }
    }
    if(!r.ok || status.startsWith('error')) toast('Chrome not running — click Launch Chrome first','err');
  } catch(e){ if(el){ el.textContent='error'; el.style.color='var(--red)'; } toast(e.message,'err'); }
}

async function checkAllLogins(){
  document.querySelectorAll('[id^="plat-status-"]').forEach(el=>{
    el.textContent = 'checking…'; el.style.color = 'var(--muted)';
  });
  try {
    const r = await j('POST','/api/chrome/check-logins');
    if(r.results){
      for(const [plat, status] of Object.entries(r.results)){
        const el = document.getElementById('plat-status-'+plat);
        if(!el) continue;
        if(status==='logged_in'){ el.textContent='● logged in'; el.style.color='var(--green)'; }
        else if(status==='not_logged_in'){ el.textContent='○ not logged in'; el.style.color='var(--muted)'; }
        else if(status==='chrome_offline'){ el.textContent='chrome offline'; el.style.color='var(--red)'; }
        else{ el.textContent=status; el.style.color='var(--red)'; }
      }
    }
  } catch(e){ toast('Login check failed: '+e.message,'err'); }
}

// ─── Scraper master toggle ─────────────────────────────────────────────────────
let _scrapingPaused = false;

async function initScrapingToggle(){
  try {
    const s = await j('GET','/api/settings');
    _scrapingPaused = !!s.scraping_paused;
    _updateScrapingBtn();
  } catch(e){}
}

function _updateScrapingBtn(){
  const btn = document.getElementById('btn-scraping-toggle');
  if(!btn) return;
  btn.textContent = _scrapingPaused ? 'Scraping: PAUSED' : 'Scraping: ON';
  btn.style.color = _scrapingPaused ? 'var(--red)' : 'var(--green)';
}

let _botShown = false;
async function botChromeView(force){
  const cmd = force || (_botShown ? 'hide' : 'show');
  const btn = document.getElementById('btn-bot-view');
  if(btn){ btn.textContent = '… '+cmd; btn.disabled = true; }
  try{
    const r = await fetch('/api/chrome/view/'+cmd, {method:'POST'});
    const d = await r.json();
    _botShown = (d && d.state === 'on-screen');
  }catch(e){ /* bot Chrome may be down */ }
  if(btn){ btn.disabled = false; btn.textContent = _botShown ? '🙈 Hide bot' : '👁 Watch bot'; }
}

async function toggleScraping(){
  try {
    if(_scrapingPaused){
      await j('POST','/api/scheduler/resume-all');
      _scrapingPaused = false;
      toast('Scraping resumed — jobs will run on schedule', 'ok');
    } else {
      await j('POST','/api/scheduler/pause-all');
      _scrapingPaused = true;
      toast('Scraping paused — no jobs will run until resumed', 'ok');
    }
    _updateScrapingBtn();
  } catch(e){ toast('Toggle failed: '+e.message,'err'); }
}

// ─── GLOBAL CONTENTOPS STATE (RUN / PAUSE / STOP) — 2026-05-28 ───────────────
// Polls /api/state/status every 10s, updates the State pill in the navbar.
// Buttons call /api/state/{run,pause,stop} — affects every cron job + manual
// fire ContentOps-wide. Does NOT touch Ollama / llama-server (shared infra).
async function refreshStateBadge(){
  try {
    const r = await fetch('/api/state/status');
    const d = await r.json();
    const pill = document.getElementById('h-state');
    if(!pill) return;
    if(!d.ok){ pill.textContent='State: ?'; pill.style.color='var(--muted)'; return; }
    const s = d.state || {};
    if(s.status === 'running'){
      pill.textContent='🟢 RUNNING';
      pill.style.color='var(--green)';
    } else if(s.status === 'paused'){
      let countdown = '';
      if(s.until){
        const ms = new Date(s.until).getTime() - Date.now();
        if(ms > 0){
          const m = Math.floor(ms/60000), sec = Math.floor((ms%60000)/1000);
          countdown = ` (${m}m${sec}s left)`;
        }
      } else { countdown = ' (indef)'; }
      pill.textContent = '🟡 PAUSED' + countdown;
      pill.style.color='var(--gold)';
      pill.title = s.reason || '';
    } else if(s.status === 'stopped'){
      pill.textContent='🔴 STOPPED';
      pill.style.color='var(--red)';
      pill.title = s.reason || '';
    }
  } catch(e){ /* leave pill as-is */ }
}

async function stateAction(action){
  // pause is now handled by the popover menu (togglePauseMenu + firePause) —
  // this function still owns RUN and STOP, which are single-action.
  let url;
  if(action === 'run'){ url='/api/state/run'; }
  else if(action === 'stop'){
    if(!confirm('STOP ContentOps?\\n\\nAll cron jobs + manual fires will skip until you click RUN. Ollama / llama-server keep running (shared with CareerOps).')) return;
    url = '/api/state/stop';
  }
  else { return; }
  try {
    const r = await fetch(url, {method:'POST'});
    const d = await r.json();
    if(d.ok){
      toast('State → ' + d.state.status, 'ok');
      refreshStateBadge();
      // 2026-05-28 — UX upgrade: explicit RUN click also fires one pipeline
      // cycle so the operator sees IMMEDIATE work instead of waiting for the
      // next cron tick (could be 0-60 min). Auto-resume from a timed pause
      // does NOT go through this path (it expires silently via should_run),
      // so this surprise-side-effect only happens on a real user click.
      if(action === 'run' && typeof runPipeline === 'function'){
        toast('Firing one pipeline cycle so you see immediate work…', 'ok');
        try { await runPipeline(); } catch(e){ /* runPipeline shows its own toast on err */ }
      }
    } else {
      toast('State change failed: ' + (d.error||'?'), 'err');
    }
  } catch(e){ toast('State change failed: '+e, 'err'); }
}

// 2026-05-28 — PAUSE popover (replaces the ugly window.prompt).
// togglePauseMenu opens/closes the menu; firePause sends the actual request.
// Click outside the menu closes it (registered once globally below).
function togglePauseMenu(ev){
  ev.stopPropagation();
  const m = document.getElementById('pause-menu');
  if(!m) return;
  m.style.display = (m.style.display === 'none' ? 'block' : 'none');
}

async function firePause(mins){
  document.getElementById('pause-menu').style.display = 'none';
  const url = '/api/state/pause?minutes=' + mins;
  try {
    const r = await fetch(url, {method:'POST'});
    const d = await r.json();
    if(d.ok){
      const label = mins === 0 ? 'paused indefinitely' : ('paused ' + mins + ' min');
      toast(label, 'ok');
      refreshStateBadge();
    } else {
      toast('Pause failed: ' + (d.error||'?'), 'err');
    }
  } catch(e){ toast('Pause failed: '+e, 'err'); }
}

// Close the pause menu when clicking anywhere else
window.addEventListener('click', function(){
  const m = document.getElementById('pause-menu');
  if(m && m.style.display !== 'none') m.style.display = 'none';
});

// Poll state every 10s so the countdown ticks + auto-resume is visible
refreshStateBadge();
setInterval(refreshStateBadge, 10000);

async function runNicheNow(name){
  try {
    await j('POST','/api/scheduler/run/'+encodeURIComponent(name));
    toast('scraped '+name, 'ok');
    await reload();
  } catch(ex) { toast('run failed: '+ex, 'err'); }
}

async function reloadScheduler(){
  try {
    await j('POST','/api/scheduler/reload');
    toast('scheduler reloaded', 'ok');
    await reload();
  } catch(ex) { toast('reload failed: '+ex, 'err'); }
}

async function setNicheEnabled(name, enabled){
  // Disabling sets interval to 0 (which the scheduler treats as paused).
  // Enabling restores to 360 min (6hr) if the current interval is 0.
  try {
    const niches = await j('GET','/api/niches');
    const cur = (niches||{})[name] || {};
    const curInterval = cur.scrape_interval_minutes ?? 360;
    const newInterval = enabled ? (curInterval || 360) : 0;
    await j('POST','/api/niches/'+encodeURIComponent(name), {scrape_interval_minutes: newInterval});
    await j('POST','/api/scheduler/reload');
    toast((enabled?'Enabled':'Disabled')+' scraping for '+name, 'ok');
    await reload();
  } catch(ex){ toast('Failed: '+ex,'err'); }
}

async function setNicheInterval(name, rawVal){
  const val = parseInt(rawVal);
  if(val === -1){
    // "Custom…" — prompt for minutes
    const custom = prompt('Enter scrape interval in minutes (e.g. 240 = 4h, 480 = 8h):');
    if(!custom || isNaN(parseInt(custom))) return;
    const mins = Math.max(15, parseInt(custom)); // minimum 15 min
    await _saveNicheInterval(name, mins);
    return;
  }
  await _saveNicheInterval(name, val);
}

async function _saveNicheInterval(name, mins){
  try {
    await j('POST','/api/niches/'+encodeURIComponent(name), {scrape_interval_minutes: mins});
    await j('POST','/api/scheduler/reload');
    const label = mins===0?'disabled':(mins<60?mins+'m':(mins/60)+'h');
    toast('Set '+name+' interval to '+label, 'ok');
    await reload();
  } catch(ex){ toast('Failed: '+ex,'err'); }
}
document.addEventListener('click', e => {
  const t = e.target.closest('.tab');
  if (t) showTab(t.dataset.tab);
});

async function runPipeline(){
  // 2026-05-31: /api/run-pipeline now spawns one full agentic OODA cycle
  // (render → QA → dispatch) and returns immediately. The cycle runs ~5-15
  // min in the background; outcome lands in data/agentic/outcomes.jsonl.
  const b = document.getElementById('btn-run');
  const was = b ? b.textContent : null;
  if (b) { b.textContent='⏳ Firing cycle...'; b.disabled = true; }
  try {
    const r = await j('POST','/api/run-pipeline');
    if (r.ok && r.fired) {
      toast('agentic cycle fired (pid '+r.pid+') — renders + dispatches in ~5–15 min · tail data/agentic_24x7.log', 'ok');
    } else if (r.error) {
      toast('cycle blocked: '+r.error+(r.hint ? ' ('+r.hint+')' : ''), 'err');
    } else {
      toast('cycle response unclear', 'err');
    }
  } catch(e){ toast('pipeline failed: '+e.message, 'err'); }
  if (b) { b.textContent = was; b.disabled = false; }
  await reload();
}

// ── Manual burst (scrape → render → post; reuses scheduled handlers) ────────
let _burstPoll = null;
function toggleBurstPanel(){
  const p = document.getElementById('burst-panel');
  const open = p.style.display === 'none';
  p.style.display = open ? 'block' : 'none';
  if (open) pollBurst();           // refresh status when opening
}
async function startBurst(){
  const n = id => parseInt(document.getElementById(id).value || '0', 10);
  const lane_counts = { news: n('burst-news'), education: n('burst-education'), security: n('burst-security') };
  if (lane_counts.news + lane_counts.education + lane_counts.security <= 0){
    toast('set at least one lane > 0', 'err'); return;
  }
  const platforms = [];
  ['linkedin','x','instagram','youtube'].forEach(pf => {
    if (document.getElementById('burst-pf-'+pf).checked) platforms.push(pf);
  });
  const body = {
    lane_counts,
    niches: document.getElementById('burst-niches').value.trim() || 'all',
    platforms,
    dry_run: document.getElementById('burst-dry').checked,
  };
  const b = document.getElementById('btn-burst-start');
  b.disabled = true; b.textContent = '⏳ starting…';
  try {
    const r = await j('POST','/api/manual-burst', body);
    if (r.ok && r.fired){ toast('burst fired (pid '+r.pid+') — '+(r.hint||''), 'ok'); pollBurst(); }
    else toast('burst not started: '+(r.error||'unknown'), 'err');
  } catch(e){
    // 409 = already running
    toast('burst rejected: '+e.message, 'err');
  }
  b.disabled = false; b.textContent = 'Start burst';
}
async function pollBurst(){
  if (_burstPoll) clearTimeout(_burstPoll);
  let st;
  try { st = await j('GET','/api/manual-burst/status'); }
  catch(e){ return; }
  const pill = document.getElementById('burst-pill');
  const line = document.getElementById('burst-status-line');
  const startBtn = document.getElementById('btn-burst-start');
  const running = !!st.running;
  if (st.state && st.state !== 'idle'){
    pill.style.display = 'inline-block';
    pill.textContent = '⚡ burst: ' + st.state + (running ? '…' : '');
    pill.style.background = running ? 'var(--gold)' : (st.state==='error' ? 'var(--red)' : 'var(--border)');
    pill.style.color = running ? '#000' : '';
  } else {
    pill.style.display = 'none';
  }
  if (line){
    const parts = [];
    if (st.lane_counts) parts.push('lanes '+JSON.stringify(st.lane_counts));
    if (st.renders && st.renders.length) parts.push('renders '+st.renders.length);
    if (typeof st.posted === 'number') parts.push('posted '+st.posted);
    if (typeof st.failed === 'number' && st.failed) parts.push('failed '+st.failed);
    if (st.errors && st.errors.length) parts.push('⚠ '+st.errors.length+' error(s)');
    line.textContent = st.state==='idle' ? 'no burst yet' : (st.state + ' — ' + parts.join(' · '));
  }
  if (startBtn) startBtn.disabled = running;
  if (running) _burstPoll = setTimeout(pollBurst, 5000);   // keep polling while live
}

async function refreshInfluencers(){
  try{ await j('POST','/api/refresh-influencers'); toast('influencers refreshed', 'ok'); await reload(); }
  catch(e){ toast('influencer refresh failed: '+e.message, 'err'); }
}

async function scrapeOne(){
  const niche = prompt('Niche name:', 'AI');
  if(!niche) return;
  try{ const r = await j('POST','/api/scrape?niche='+encodeURIComponent(niche)); toast('scraped '+r.niche+': +'+r.inserted, 'ok'); await reload(); }
  catch(e){ toast('scrape failed: '+e.message, 'err'); }
}

async function publish(scriptId, mode){
  // Redirect to browser-post for all selected platforms
  const boxes = Array.from(document.querySelectorAll(`input[type=checkbox][data-sid-browser="${scriptId}"]:checked`));
  if(!boxes.length){
    toast('pick at least one platform in the 🌐 Browser row below', 'err'); return;
  }
  await browserPost(scriptId);
}

async function enqueueProduction(scriptId){
  try{ const r = await j('POST','/api/enqueue/'+scriptId); toast('queued #'+scriptId+' for Claude video production', 'ok'); await reload(); }
  catch(e){ toast('enqueue failed: '+e.message, 'err'); }
}

// --- Browser post (Manus-style, no OAuth) ---
async function browserPost(scriptId){
  const boxes = Array.from(document.querySelectorAll('input[type=checkbox][data-sid-browser="'+scriptId+'"]:checked'));
  const platforms = boxes.map(b => b.dataset.platform);
  if (!platforms.length) { toast('pick at least one platform', 'err'); return; }
  try {
    const r = await j('POST', '/api/browser-post/' + scriptId, { platforms });
    const vpnote = r.video_path ? '' : ' (text-only — no video rendered yet)';
    toast('queued #' + scriptId + ' for browser post to ' + platforms.join(', ') + vpnote, 'ok');
    await reload();
  } catch(e){ toast('browser-post failed: ' + e.message, 'err'); }
}

// --- Niche edit ---
async function saveNiche(name){
  const auto = document.querySelector('input[data-niche-auto="'+name+'"]').checked;
  const interval = parseInt(document.querySelector('input[data-niche-interval="'+name+'"]').value, 10) || 60;
  const threshold = parseInt(document.querySelector('input[data-niche-threshold="'+name+'"]').value, 10) || 70;
  const targets = Array.from(document.querySelectorAll('input[data-niche-targets="'+name+'"]:checked')).map(b => b.dataset.cid);
  const settings = { auto_publish: auto, scrape_interval_minutes: interval, viral_threshold: threshold, target_channels: targets };
  try{ await j('POST', '/api/niches/' + encodeURIComponent(name), settings); toast('saved niche ' + name, 'ok'); }
  catch(e){ toast('save failed: ' + e.message, 'err'); }
}

async function scrapeOneNiche(name){
  try{ const r = await j('POST', '/api/scrape?niche=' + encodeURIComponent(name)); toast(name + ': +' + r.inserted + ' items', 'ok'); await reload(); }
  catch(e){ toast('scrape failed: ' + e.message, 'err'); }
}

// --- Creator watchlist ---
async function addCreator(){
  const payload = {
    name: document.getElementById('ac-name').value.trim(),
    handle: document.getElementById('ac-handle').value.trim(),
    platform: document.getElementById('ac-platform').value,
    channel_id: document.getElementById('ac-channel').value.trim(),
    lane: document.getElementById('ac-lane').value.trim(),
    niches: document.getElementById('ac-niches').value.split(',').map(s=>s.trim()).filter(Boolean),
    notes: document.getElementById('ac-notes').value.trim(),
  };
  if (!payload.name) { toast('name is required', 'err'); return; }
  try{ await j('POST', '/api/creators', payload); toast('added creator ' + payload.name, 'ok'); await reload(); }
  catch(e){ toast('add failed: ' + e.message, 'err'); }
}

async function removeCreator(name, platform){
  if (!confirm('Remove ' + name + ' (' + platform + ') from the watchlist?')) return;
  try{ await j('DELETE', '/api/creators/' + encodeURIComponent(name) + '?platform=' + encodeURIComponent(platform)); toast('removed ' + name, 'ok'); await reload(); }
  catch(e){ toast('remove failed: ' + e.message, 'err'); }
}

async function viewCreator(name){
  const slot = document.getElementById('creator-detail-' + name.replace(/[^a-z0-9]/gi,'_'));
  if (!slot) return;
  if (slot.style.display !== 'none' && slot.innerHTML) { slot.style.display='none'; return; }
  slot.style.display = '';
  slot.innerHTML = '<div class=mono style="color:var(--muted);font-size:11px">Loading…</div>';
  try{
    const d = await j('GET', '/api/creators/' + encodeURIComponent(name));
    const vids = (d.recent_videos||[]).map(v => '<div style="padding:5px 0;border-bottom:1px solid var(--border)"><a href="' + v.url + '" target="_blank">' + v.title + '</a><div class=mono style="color:var(--muted);font-size:11px">' + v.published + '</div></div>').join('');
    const pats = (d.patterns||[]).map(p => {
      const pp = p.pattern || {};
      return '<div style="margin-top:8px;padding:8px;background:#141a21;border-radius:4px">' +
        '<div class=mono style="color:var(--muted);font-size:11px">' + p.title + ' · ' + p.published + '</div>' +
        '<div style="margin-top:5px;font-size:12px"><b style="color:var(--gold)">Hook:</b> ' + (pp.hook_archetype||'?') + ' — "' + ((pp.hook_words||'').slice(0,100)) + '"</div>' +
        '<div style="font-size:12px"><b style="color:var(--teal)">Structure:</b> ' + (pp.structure||'?') + '</div>' +
        '<div style="font-size:12px"><b style="color:var(--teal)">Pacing:</b> ' + (pp.pacing||'?') + ' · <b style="color:var(--teal)">CTA:</b> ' + (pp.cta_style||'?') + '</div>' +
        '<div style="font-size:12px"><b style="color:var(--teal)">Emotional arc:</b> ' + (pp.emotional_arc||'?') + '</div>' +
        '<div style="font-size:12px;color:var(--gold);margin-top:3px"><b>Takeaway:</b> ' + (pp.transferable_takeaway||'?') + '</div>' +
      '</div>';
    }).join('');
    slot.innerHTML =
      '<h4 style="color:var(--gold);font-size:12px;margin:0 0 6px">Recent videos (' + (d.recent_videos||[]).length + ')</h4>' +
      (vids || '<p style="color:var(--muted);font-size:11px">No videos fetched — add a channel_id to enable RSS scraping, or click Refresh influencers in the top bar.</p>') +
      '<h4 style="color:var(--gold);font-size:12px;margin:14px 0 6px">Extracted patterns (' + (d.patterns||[]).length + ')</h4>' +
      (pats || '<p style="color:var(--muted);font-size:11px">No patterns yet. Click Refresh influencers to scrape + extract.</p>');
  } catch(e){ slot.innerHTML = '<div style="color:var(--red)">error: ' + e.message + '</div>'; }
}

reload();
setInterval(reload, 30000);
</script>
</body>
</html>
"""


# ─── Remotion Studio integration + renders gallery (added 2026-05-14) ────────
#
# Operator asked: "put this in the content ops too the link for opening this
# so all the things goes to ContentOps and that is the main i mean the remotion
# studio so we can open it and see all the renders there"
#
# Remotion Studio is a dev server (port 3000 by default) that previews
# compositions interactively. We don't embed it -- we launch it as a subprocess
# from the Remotion project dir and link out.
# Renders gallery walks data/renders/<id>/ dirs and surfaces every final.mp4
# with metadata (lane, render_id, qa decision) so the operator can review
# all v2 outputs in one place.

REMOTION_PROJECT_DIR = Path(__file__).resolve().parents[2] / "data" / "remotion_renders" / "openai-security-explainer"
REMOTION_STUDIO_PORT = 3000
_remotion_studio_proc: dict[str, Any] = {"pid": None, "started_at": None}


def _remotion_studio_running() -> bool:
    """Probe whether anything is listening on Remotion Studio's port."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", REMOTION_STUDIO_PORT), timeout=0.5):
            return True
    except OSError:
        return False


@app.post("/api/remotion/start")
def remotion_start() -> dict[str, Any]:
    """Spawn `npx remotion studio` in the Remotion project dir if it is not
    already running. Returns the status + URL the dashboard should open."""
    import time as _t
    if _remotion_studio_running():
        return {
            "status": "already_running",
            "url": f"http://127.0.0.1:{REMOTION_STUDIO_PORT}",
            "project_dir": str(REMOTION_PROJECT_DIR),
        }
    if not REMOTION_PROJECT_DIR.exists():
        raise HTTPException(404, f"Remotion project dir not found at {REMOTION_PROJECT_DIR}")
    try:
        # Use shell=True on Windows so npx resolves through cmd.exe PATH.
        proc = subprocess.Popen(
            "npx remotion studio",
            shell=True,
            cwd=str(REMOTION_PROJECT_DIR),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        _remotion_studio_proc["pid"] = proc.pid
        _remotion_studio_proc["started_at"] = _t.time()
    except Exception as ex:
        raise HTTPException(500, f"failed to spawn npx remotion studio: {type(ex).__name__}: {ex}")
    # Wait up to 12s for the port to come up so the operator's click "just works"
    for _ in range(24):
        _t.sleep(0.5)
        if _remotion_studio_running():
            return {
                "status": "started",
                "url": f"http://127.0.0.1:{REMOTION_STUDIO_PORT}",
                "pid": _remotion_studio_proc["pid"],
                "project_dir": str(REMOTION_PROJECT_DIR),
            }
    return {
        "status": "spawning",
        "url": f"http://127.0.0.1:{REMOTION_STUDIO_PORT}",
        "note": "Studio is still starting (npx + bundler warm-up); try the URL in ~10s.",
        "pid": _remotion_studio_proc["pid"],
        "project_dir": str(REMOTION_PROJECT_DIR),
    }


@app.get("/api/remotion/status")
def remotion_status() -> dict[str, Any]:
    return {
        "running": _remotion_studio_running(),
        "url": f"http://127.0.0.1:{REMOTION_STUDIO_PORT}",
        "project_dir": str(REMOTION_PROJECT_DIR),
        "pid": _remotion_studio_proc.get("pid"),
    }


@app.get("/api/renders/list")
def renders_list(limit: int = 30) -> dict[str, Any]:
    """Walk data/renders/<id>/ and return the N most recent that have a
    final.mp4 + manifest. Sorted newest first by mtime."""
    renders_root = Path(__file__).resolve().parents[2] / "data" / "renders"
    out: list[dict[str, Any]] = []
    if not renders_root.exists():
        return {"renders": [], "renders_root": str(renders_root)}
    dirs = sorted(
        (d for d in renders_root.iterdir() if d.is_dir()),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    for d in dirs[: limit * 2]:  # over-fetch in case some lack final.mp4
        final = d / "final.mp4"
        if not final.exists():
            continue
        meta: dict[str, Any] = {
            "render_id": d.name,
            "mtime": d.stat().st_mtime,
            "final_mp4_url": f"/renders/{d.name}/final.mp4",
            "size_mb": round(final.stat().st_size / (1024 * 1024), 1),
        }
        # Pull lane/topic/qa from whichever sidecar exists
        for side in ("result.json", "manifest.json", "spec.json"):
            sp = d / side
            if not sp.exists():
                continue
            try:
                blob = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            for k in ("lane", "topic", "render_id"):
                if blob.get(k):
                    meta.setdefault(k, blob[k])
            if "qa" in blob and isinstance(blob["qa"], dict):
                meta["qa_decision"] = blob["qa"].get("decision")
                meta["qa_score"] = blob["qa"].get("score")
            if blob.get("format") == "motion_diagram_v2":
                meta["engine"] = "motion_diagram_v2"
            elif blob.get("format") == "gold_explainer_v1":
                meta["engine"] = "gold_explainer_v1"
            break
        # Optional: pick a thumbnail (carousel slide 1 if it exists, else nothing)
        for thumb_candidate in (d / "carousel" / "slide_01.png",
                                 d / "loop.gif"):
            if thumb_candidate.exists():
                rel = thumb_candidate.relative_to(renders_root)
                meta["thumb_url"] = f"/renders/{rel.as_posix()}"
                break
        out.append(meta)

    # 2026-06-12 -- also surface diagram_explainer / make_diagram_video.py output.
    # Those render to outputs/diagrams/<slug>/ (NOT data/renders/), so the whole
    # infographic lane was invisible here -- operator "didn't see anything related
    # to that". Merge them in, then sort newest-first across both sources.
    diagrams_root = renders_root.parent.parent / "outputs" / "diagrams"
    if diagrams_root.exists():
        ddirs = sorted(
            (d for d in diagrams_root.iterdir() if d.is_dir()),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        for d in ddirs[: limit * 2]:
            final = d / "final.mp4"
            if not final.exists():
                continue
            dmeta: dict[str, Any] = {
                "render_id": d.name,
                "source": "diagram",
                "lane": "infographic",
                "engine": "diagram_explainer",
                "mtime": d.stat().st_mtime,
                "final_mp4_url": f"/diagrams/{d.name}/final.mp4",
                "size_mb": round(final.stat().st_size / (1024 * 1024), 1),
            }
            sp = d / "spec.json"
            if sp.exists():
                try:
                    blob = json.loads(sp.read_text(encoding="utf-8"))
                    dmeta["topic"] = blob.get("topic") or blob.get("title") or d.name
                except Exception:
                    pass
            for thumb in ("cover_9x16.png", "thumbnail.png", "preview.gif"):  # cover first: the gallery card should show the title card, not a deep content frame
                if (d / thumb).exists():
                    dmeta["thumb_url"] = f"/diagrams/{d.name}/{thumb}"
                    break
            out.append(dmeta)

    out.sort(key=lambda m: m.get("mtime", 0), reverse=True)
    return {"renders": out[:limit], "renders_root": str(renders_root)}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=4008)
