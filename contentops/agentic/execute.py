"""EXECUTE phase — run the chosen tool chain. Returns concrete artifact paths."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def stage_for_publisher(action: dict[str, Any], artifacts: dict[str, str]) -> Path | None:
    """Copy the rendered artifact into data/motion_diagram_approval_queue/<render_id>/
    so the hourly Windows Task Scheduler publisher picks it up.

    The publisher reads the queue, picks a platform with remaining capacity,
    and dispatches via cdp_posters. Auto-post stays gated on platform-level
    settings (LinkedIn=1/day, X=24/day, etc).
    """
    import json, os, shutil, re
    from datetime import datetime, timezone
    final_mp4 = artifacts.get("final_voiceover.mp4") or artifacts.get("final.mp4")
    if not final_mp4 or not Path(final_mp4).exists():
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", action["topic"].lower()).strip("_")[:60]
    render_id = f"agentic_{slug}_{int(__import__('time').time())}"
    queue_dir = ROOT / "data" / "motion_diagram_approval_queue" / render_id
    queue_dir.mkdir(parents=True, exist_ok=True)
    # Copy expected files (publisher looks for these names)
    src_dir = Path(final_mp4).parent
    for name in ("final_voiceover.mp4", "final.mp4", "thumbnail.png",
                 "preview.gif", "caption.md", "spec.json"):
        src = src_dir / name
        if src.exists():
            shutil.copy(src, queue_dir / name)
    # Rename final_voiceover.mp4 -> final.mp4 + final_f5.mp4 so publisher finds it
    if (queue_dir / "final_voiceover.mp4").exists():
        shutil.copy(queue_dir / "final_voiceover.mp4", queue_dir / "final.mp4")
        shutil.copy(queue_dir / "final_voiceover.mp4", queue_dir / "final_f5.mp4")
    # 2026-05-21 -- generate cover.png AND bake it into video frame 0.
    # Cover.png is also kept for platforms that support custom cover upload
    # (TikTok / IG Reels / YouTube thumbnail), but baking into the video's
    # first 1.2s solves the grid-thumbnail problem on EVERY platform without
    # per-platform upload code (LinkedIn, X, Threads pick first-frame as thumb).
    spec_path = queue_dir / "spec.json"
    if spec_path.exists():
        try:
            from contentops.cover_image import generate_cover_from_spec
            spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
            cover_out = queue_dir / "cover.png"
            generate_cover_from_spec(spec_data, cover_out)
            # Bake cover into the first 1.2s of every video file in the queue.
            # In-place: overwrites final.mp4 / final_f5.mp4 etc with the
            # cover-prepended versions. Idempotent — `.cover_baked` marker
            # files prevent re-baking on subsequent calls.
            from contentops.cover_prepend import prepend_cover_inplace
            baked = prepend_cover_inplace(queue_dir, cover_duration_s=1.2)
            if baked:
                print(f"[stage] cover baked into {len(baked)} video files")
        except Exception as ex:
            print(f"[stage] WARN cover pipeline failed: {type(ex).__name__}: {ex}")
    auto_approve = os.environ.get("CONTENTOPS_AUTO_APPROVE_QA_SHIP", "").lower() == "true"

    # Manifest matching what nightly_publisher expects
    manifest = {
        "render_id": render_id,
        "topic": action["topic"],
        "lane": "education",
        "score": float(action.get("score") or 75.0),
        "niche": "poster_light",
        "voice_engine": "sisterproject-f5tts",
        "final_mp4": str(queue_dir / "final.mp4"),
        "staged_at": datetime.now(timezone.utc).isoformat(),
        "status": "approved" if auto_approve else "pending_approval",
        "approved": auto_approve,
        "auto_approved": auto_approve,
        "source": "contentops.agentic.execute.stage_for_publisher",
        "agentic_action": action,
    }
    (queue_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, default=str), encoding="utf-8")

    # Record in the shipped ledger (dedup source-of-truth, rule #7). content_id
    # == render_id so the publisher can advance it to 'posted' later. Hashes come
    # from the original render dir (voiceover_script.txt + narration.wav aren't
    # copied into the queue). Best-effort: never block staging on a ledger error.
    try:
        from contentops import ledger
        src = Path(final_mp4).parent
        script_txt = src / "voiceover_script.txt"
        narration = src / "narration.wav"
        spec_src = src / "spec.json"
        script_h = (ledger.text_hash(script_txt.read_text(encoding="utf-8"))
                    if script_txt.exists() else None)
        visual_h = None
        spec_sources: list = []
        if spec_src.exists():
            try:
                _sd = json.loads(spec_src.read_text(encoding="utf-8"))
                visual_h = ledger.json_hash(_sd)
                spec_sources = _sd.get("source_urls") or []
            except Exception:
                visual_h = ledger.file_hash(spec_src)
        merged_sources = list(dict.fromkeys((action.get("source_urls") or []) + spec_sources))
        ledger.record_generated(
            render_id, action["topic"],
            source_urls=merged_sources,
            script_hash=script_h,
            visual_hash=visual_h,
            voiceover_hash=ledger.file_hash(narration),
            template=action.get("template"),
            renderer=action.get("renderer_id"),
        )
    except Exception as ex:
        print(f"[stage] WARN ledger.record_generated failed: {type(ex).__name__}: {ex}")

    return queue_dir


def dispatch_via_publisher(*, platforms: list[str], max_posts: int = 1,
                            fan_out_rounds: int = 1) -> dict[str, Any]:
    """Invoke scripts/nightly_publisher.py.

    fan_out_rounds=1  : ONE round; publisher picks best platform per staged render
                        (default behavior; e.g. all renders -> X).
    fan_out_rounds=N  : N rounds, each round picks a different platform per
                        render (since _platforms_already_used_for_render
                        excludes already-used platforms). Effectively posts
                        each render to UP TO N platforms.
                        Set fan_out_rounds=6 to attempt all 6 supported
                        platforms; the publisher's per-platform caps + spacing
                        will short-circuit once exhausted.

    Returns: {ok, elapsed_s, rounds: [...]}
    """
    import subprocess as _sp, time as _t
    py = str(ROOT / ".venv" / "Scripts" / "python.exe")
    plats_csv = ",".join(platforms) or "x,threads,linkedin,instagram,youtube"
    rounds_log: list[dict[str, Any]] = []
    t_total = _t.time()
    consecutive_zero_rounds = 0
    for round_idx in range(max(1, fan_out_rounds)):
        cmd = [py, "scripts/nightly_publisher.py",
               "--platforms", plats_csv,
               "--max-posts", str(max_posts),
               "--stagger-s", "60"]
        t0 = _t.time()
        try:
            r = _sp.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=900)
        except _sp.TimeoutExpired:
            rounds_log.append({"round": round_idx + 1, "error": "timeout",
                               "elapsed_s": _t.time() - t0})
            break
        # Parse "posts_attempted=N" from publisher's final log line
        n_attempted = 0
        for line in r.stdout.splitlines():
            if "posts_attempted=" in line:
                try:
                    n_attempted = int(line.split("posts_attempted=")[1].split()[0])
                except Exception:
                    pass
        rounds_log.append({
            "round": round_idx + 1,
            "rc": r.returncode,
            "elapsed_s": round(_t.time() - t0, 1),
            "posts_attempted": n_attempted,
            "stdout_tail": r.stdout[-600:],
        })
        # Short-circuit: if 2 rounds in a row attempted 0 posts, we're exhausted
        if n_attempted == 0:
            consecutive_zero_rounds += 1
            if consecutive_zero_rounds >= 2:
                print(f"[dispatch] no more posts to make (2 empty rounds); stopping")
                break
        else:
            consecutive_zero_rounds = 0
    return {
        "ok": True,
        "elapsed_s": round(_t.time() - t_total, 1),
        "rounds": rounds_log,
        "total_posts_attempted": sum(r.get("posts_attempted", 0) for r in rounds_log),
    }


def execute_action(action: dict[str, Any], route: dict[str, Any]) -> dict[str, Any]:
    """Run the action via the routed tools. Returns {ok, artifacts, elapsed_s}."""
    if action.get("type") == "noop":
        return {"ok": True, "artifacts": {}, "elapsed_s": 0, "note": "noop"}

    renderer = route.get("renderer")
    if not renderer:
        return {"ok": False, "error": "no renderer in route", "artifacts": {}}

    topic = action["topic"]
    template = action.get("template", "architecture_map")
    # 2026-06-06 (operator): default the autonomous loop to edge-tts Ava too, so 24/7
    # renders match the news + diagram pipelines (route.py already ranks edge_tts_ava
    # as tts_primary). Was "auto", which resolved to F5 (the voice the operator moved off).
    voice = action.get("voice", "edge")

    # Build command from renderer registry template
    cmd_template = renderer.get("command_template", "")
    if not cmd_template:
        return {"ok": False, "error": "renderer has no command_template",
                "artifacts": {}}

    # 2026-05-31: cmd_template is a DISPLAY string only. The real subprocess
    # argv is built by _build_argv() below, which handles per-renderer fields
    # directly. So if the template format fails (e.g. catalog adds a new
    # placeholder before this map catches up), log a warning instead of
    # aborting the whole cycle — the actual execution still works.
    try:
        cmd_str = cmd_template.format(
            topic=topic, template=template, voice=voice,
            mode=action.get("mode", "news"),
            **{k: v for k, v in action.items()
               if k not in ("topic", "template", "voice", "mode")},
        )
    except KeyError as ex:
        cmd_str = f"({cmd_template!r} display-format failed: missing {ex})"
        print(f"[execute] WARN: {cmd_str} — continuing with _build_argv argv")

    print(f"[execute] {cmd_str}")
    t0 = time.time()
    # Split safely — topic might have spaces. Build argv directly instead of
    # relying on shlex.split() which can mangle quoted topics on Windows.
    argv = _build_argv(renderer, action)
    # 2026-05-24 — explicit UTF-8 encoding + PYTHONIOENCODING env so smart
    # quotes in topic ("Germany Doxes 'UNKN,'...") don't crash the subprocess
    # on Windows cp1252 systems. Also set errors='replace' so a single bad
    # byte in subprocess output doesn't kill our error-logging path.
    import os as _os
    env = _os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("CONTENTOPS_STORY_TIER", "bulk")
    env.setdefault("CONTENTOPS_LLM_TIMEOUT_S", "90")
    env.setdefault("CONTENTOPS_STRICT_MECH_LLM", "1")
    try:
        r = subprocess.run(
            argv, cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            env=env,
            timeout=1200,  # 20 min max per render
        )
        elapsed = time.time() - t0
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "render timed out at 20min",
                "artifacts": {}, "elapsed_s": time.time() - t0}

    # 2026-05-24 — None-safe stdout/stderr access. When a subprocess fails
    # extremely early (DLL load, missing module, fork failure) stdout/stderr
    # can be None. Previous code crashed on r.stdout[-1500:] which masked
    # the real error. Coerce to empty string so logging always works.
    _stderr_tail = (r.stderr or "")[-1500:]
    _stdout_tail = (r.stdout or "")[-1500:]
    if r.returncode != 0:
        return {
            "ok": False,
            "error": f"renderer rc={r.returncode}",
            "stderr_tail": _stderr_tail,
            "stdout_tail": _stdout_tail,
            "artifacts": {},
            "elapsed_s": elapsed,
        }

    # Resolve output dir based on renderer convention
    slug = _slugify(topic)
    if renderer["id"] == "news_recap":
        out_dir = ROOT / "outputs" / "news" / slug
    else:
        out_dir = ROOT / "outputs" / slug

    artifacts = _collect_artifacts(out_dir)

    return {
        "ok": bool(artifacts.get("final_mp4")),
        "artifacts": artifacts,
        "elapsed_s": elapsed,
        "stdout_tail": _stdout_tail[-500:],  # use the safely-coerced version
    }


def _normalize_topic_for_argv(topic: str) -> str:
    """Strip smart-quotes + other Unicode-fancy punctuation that can crash
    Windows subprocess argv passing.

    Scraped news titles often contain typographer's quotes (U+201C/U+201D
    curly doubles, U+2018/U+2019 curly singles, U+2014 em-dash). These are
    valid UTF-8 but get mangled if the subprocess opens stdout in cp1252
    codepage (Windows default). The render subprocess then either crashes
    with UnicodeEncodeError mid-output, or worse — runs silently producing
    broken output. Normalizing to ASCII at the argv layer is the safe
    upstream fix.
    """
    if not topic:
        return ""
    out = (topic
        .replace("“", '"').replace("”", '"')  # curly double → straight
        .replace("‘", "'").replace("’", "'")  # curly single → straight
        .replace("—", "-").replace("–", "-")  # em/en dash → hyphen
        .replace("…", "...")                       # ellipsis → 3 dots
        .replace(" ", " ")                          # nbsp → space
    )
    return out


def _build_argv(renderer: dict, action: dict) -> list[str]:
    """Build subprocess argv list for the renderer. Hard-coded per id to avoid
    shell-quoting gotchas on Windows."""
    py = str(ROOT / ".venv" / "Scripts" / "python.exe")
    # Normalize topic before passing as argv — see _normalize_topic_for_argv docstring
    if "topic" in action:
        action = {**action, "topic": _normalize_topic_for_argv(action["topic"])}
    if renderer["id"] == "news_recap":
        return [
            py, "scripts/make_news_video.py",
            "--topic", action["topic"],
            "--mode", action.get("mode", "news"),
        ]
    if renderer["id"] == "diagram_explainer":
        return [
            py, "scripts/make_diagram_video.py",
            "--topic", action["topic"],
        ]
    raise ValueError(f"no argv builder for renderer {renderer['id']}")


def _slugify(text: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80] or "infographic"


def _collect_artifacts(out_dir: Path) -> dict[str, str]:
    """Find expected output files under out_dir."""
    arts: dict[str, str] = {}
    if not out_dir.exists():
        return arts
    for name in ("final_voiceover.mp4", "final.mp4", "narration.wav",
                 "thumbnail.png", "preview.gif", "caption.md",
                 "post_payload.json", "spec.json"):
        p = out_dir / name
        if p.exists():
            arts[name] = str(p)
    return arts
