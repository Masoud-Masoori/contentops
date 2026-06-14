"""make_news_video.py — Hybrid NEWS / breaking-AI short (9:16) orchestrator.

Per NEWS-PIPELINE-HANDOFF.md. The abstract node-diagram scored 0/10; this builds
the operator's format: real visuals (source screenshot + logo / hero photo) in a
Ken-Burns sequence, ONE spoken beat per visual, ending on a clean white
"why it matters" recap card — synced to the clean F5 voiceover.

Pipeline (mirrors make_remotion_infographic.py; reuses its render helpers — no dup):
  plan_news_video(topic)                    [contentops/news_video.py]  research+visuals+story
    -> compose spoken script (hook + beats + cta)
    -> synth_voiceover(..., backend="f5")     [animated_infographic/voiceover.py]
    -> map each beat.visual -> a concrete staged image (screenshot/logo/photo/headline)
    -> subtitles.build_subtitles + qa_subtitles
    -> stage images + narration.wav into Remotion public/generated/<slug>/
    -> npx remotion render NewsRecapVideo
    -> _export_previews (thumbnail + gif)
    -> caption.md + post_payload.json (status=ready_for_review; never auto-posts)

Usage:
  .venv/Scripts/python.exe scripts/make_news_video.py --topic "Nvidia's newest AI chip"

Output: outputs/news/<slug>/final.mp4  (then Read the thumbnail.png to JUDGE it)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))  # import sibling-script render helpers (reuse, no dup)

REMOTION_DIR = ROOT / "data" / "remotion_renders" / "openai-security-explainer"
PUBLIC_DIR = REMOTION_DIR / "public" / "generated"
OUTPUT_ROOT = ROOT / "outputs" / "news"

from contentops.news_video import plan_news_video, NewsPlanError
from contentops.animated_infographic import synth_voiceover
from contentops import subtitles as _subs
# Shared Remotion render helpers (extracted to contentops.remotion_util when the
# infographic scripts were retired 2026-05-30).
from contentops.remotion_util import (
    audio_seconds as _audio_seconds,
    ensure_remotion_deps as _ensure_remotion_deps,
    export_previews as _export_previews,
)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80] or "news"


def _short_caption(narration: str, headline: str, idx: int) -> str:
    """Punchy on-screen caption bar text. Beat 0 = headline; others = a short, clean
    clause of the spoken line (subtitles carry the full words). Avoids cutting
    mid-phrase like '...pack 208 billion' (which dropped 'transistors')."""
    if idx == 0:
        return headline
    t = (narration or "").strip()
    if not t:
        return ""
    first = re.split(r"(?<=[.!?])\s", t)[0].strip()
    words = first.split()
    if len(words) <= 9:
        return first.rstrip(" .,:;—-")
    # Too long: cut at the last comma within the first 9 words, else first 6 words.
    head = " ".join(words[:9])
    if "," in head:
        return head[:head.rfind(",")].strip()
    return " ".join(words[:6])


def _pick_beat_visuals(beats: list[dict], visuals: dict,
                       brief: dict | None = None) -> list[tuple[str | None, str]]:
    """Assign a visual to each beat as (path, kind). Prefers real-motion stock
    VIDEO, then clean stock photos, over page-screenshots. Mapping by the story's
    declared `visual` type:
      logo     -> brand logo (kind='logo', contained), else a clip/photo
      headline -> (None, 'headline')  text card, for pacing
      else     -> a distinct stock VIDEO (kind='video'), else photo (kind='photo'),
                  else hero/inline/screenshot (kind='photo')
    """
    videos = [p for p in (visuals.get("stock_video") or []) if p and Path(p).exists()]
    stock = [p for p in (visuals.get("stock") or []) if p and Path(p).exists()]
    hero = visuals.get("hero")
    screenshot = visuals.get("screenshot")
    logo = visuals.get("logo")
    inline = [p for p in (visuals.get("inline") or []) if p]
    used: set[str] = set()
    vi = si = 0

    def next_video() -> str | None:
        nonlocal vi
        while vi < len(videos):
            p = videos[vi]; vi += 1
            if p not in used:
                used.add(p); return p
        return None

    def next_stock() -> str | None:
        nonlocal si
        while si < len(stock):
            p = stock[si]; si += 1
            if p not in used:
                used.add(p); return p
        return None

    def take(path: str | None) -> str | None:
        if path and path not in used and Path(path).exists():
            used.add(path); return path
        return None

    # PER-BEAT stock pool (2026-06-04): each beat has its own on-entity clips keyed
    # by index, so beat i shows footage matched to beat i (not a shared topic pool).
    beat_stock = visuals.get("beat_stock") or {}

    def beat_clip(idx: int) -> str | None:
        for p in beat_stock.get(str(idx), []):
            if p and p not in used and Path(p).exists():
                used.add(p); return p
        return None

    # ANCHOR beat (2026-06-04): for AI news, stock b-roll can't show "GPT-5.5" —
    # so the ONE anchor beat (the announcement, flagged by the visual director)
    # uses the REAL source: the OpenAI screenshot / company logo / press hero.
    # Stock is atmosphere for the other beats. ("anchor = real source imagery"
    # — GPT-5.5's rule; it's what makes the relevance judge pass.)
    brief_beats = (brief or {}).get("beats") or []
    anchor_idx = next((i for i, bb in enumerate(brief_beats) if bb.get("anchor")), 0)

    chosen: list[tuple[str | None, str]] = []
    for idx, b in enumerate(beats):
        vtype = (b.get("visual") or "").lower()
        if vtype == "headline":
            chosen.append((None, "headline"))
            continue
        if idx == anchor_idx:
            # Real source first for the anchor; stock only if no source exists.
            p = take(screenshot) or take(hero) or take(logo)
            if p:
                chosen.append((p, "photo")); continue
        # Other beats: this beat's OWN matched clip; then any remaining clip; then
        # real source; then a headline card. Never a shared random clip.
        p = beat_clip(idx) or next_video()
        if p:
            chosen.append((p, "video")); continue
        p = next_stock() or take(hero) or (take(inline.pop(0)) if inline else None) or take(screenshot)
        chosen.append((p, "photo") if p else (None, "headline"))
    return chosen


def _build_caption(plan: dict) -> str:
    headline = plan.get("headline", "")
    recap = plan.get("recap", {}) or {}
    bullets = recap.get("bullets", []) or []
    src = ""
    vis = plan.get("visuals", {}) or {}
    if vis.get("source_url"):
        src = f"\n\nSource: {vis['source_url']}"
    lines = [f"\U0001F4F0 {headline}", ""]
    if plan.get("hook"):
        lines.append(plan["hook"])
    if bullets:
        lines.append("")
        lines += [f"→ {b}" for b in bullets[:3]]
    if plan.get("cta"):
        lines += ["", plan["cta"]]
    lines.append(src)
    lines += ["", "#AI #AInews #ArtificialIntelligence #MASAI #SisterProject #TechNews"]
    return "\n".join(x for x in lines if x is not None).strip()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="make_news_video")
    ap.add_argument("--topic", default=None, help="Topic; omit with --auto for today's real headline")
    ap.add_argument("--auto", action="store_true",
                    help="Pull TODAY's top AI/CS headline from live feeds (operator: daily news)")
    ap.add_argument("--source-url", default=None, help="Optional explicit source article URL")
    # 2026-06-06 (operator): default edge-tts Ava — supersedes the 2026-06-04 "f5 =
    # SisterProject identity voice" choice. Operator approved the edge Ava voice on the
    # fine-tuning explainer (neutral 0% rate + fine-tune/ellipsis normalization) and
    # wants ONE consistent content voice across news + diagram + infographic.
    # Pass --voice f5 to use the F5 clone explicitly.
    ap.add_argument("--voice", default="edge", choices=["edge", "f5", "auto", "sapi"])
    ap.add_argument("--mode", default="news", choices=["news", "education"],
                    help="news = breaking-AI story; education = explainer (SAME pipeline)")
    ap.add_argument("--kicker", default=None, help="top chip label; defaults by mode")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    kicker = args.kicker or ("HOW IT WORKS" if args.mode == "education" else "AI NEWS")

    # --auto: today's REAL headline from live feeds (no stale hand-passed topic).
    if args.auto or not args.topic:
        from contentops.news_video import pick_fresh_news_topic
        fresh = pick_fresh_news_topic()
        if not fresh:
            print("[ABORT] --auto: no fresh AI/CS headline in the feeds right now.")
            return 3
        args.topic = fresh["topic"]
        args.source_url = args.source_url or fresh.get("source_url")
        print(f"[auto] TODAY's headline from {fresh['source']}: {args.topic!r}")
        print(f"[auto] source: {fresh.get('source_url')}")

    slug = slugify(args.topic)
    out_dir = Path(args.out) if args.out else OUTPUT_ROOT / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    public_slug = PUBLIC_DIR / slug
    public_slug.mkdir(parents=True, exist_ok=True)

    print(f"=== make_news_video | topic={args.topic!r} ===")
    t0 = time.time()

    # 1. Plan: research -> real visuals -> grounded story (fail-closed).
    try:
        plan = plan_news_video(args.topic, source_url=args.source_url, out_dir=out_dir, mode=args.mode)
    except NewsPlanError as ex:
        print(f"[ABORT] {ex}")
        print("        No usable source/research -> refusing to ship an ungrounded news video.")
        print("        Fix: pass --source-url <article>, or set PERPLEXITY_API_KEY for fresh research.")
        return 3

    beats = plan.get("beats") or []
    if not beats:
        print("[ABORT] story has no beats")
        return 3
    headline = plan.get("headline") or args.topic
    print(f"[1/6] Plan: {len(beats)} beats | headline={headline!r}")
    vis = plan.get("visuals", {}) or {}
    print(f"      visuals: screenshot={bool(vis.get('screenshot'))} hero={bool(vis.get('hero'))} "
          f"logo={bool(vis.get('logo'))} inline={len(vis.get('inline') or [])}")

    # 2. Spoken script = hook + every beat narration + cta (one continuous track).
    parts: list[str] = []
    if plan.get("hook"):
        parts.append(plan["hook"].strip())
    for b in beats:
        n = (b.get("narration") or "").strip()
        if n:
            parts.append(n)
    if plan.get("cta"):
        parts.append(plan["cta"].strip())
    # Join so the voice STOPS between lines (each beat sentence-terminated).
    narration_text = _subs.join_for_speech(parts)
    if len(narration_text) < 20:
        print("[ABORT] narration too short to synth")
        return 3

    audio_path = out_dir / "narration.wav"
    actual_audio = synth_voiceover(narration_text, audio_path, backend=args.voice)
    audio_seconds = _audio_seconds(Path(actual_audio))
    duration_frames = int(max(600, (audio_seconds + 1.0) * 30))  # +1s tail, min 20s
    print(f"[2/6] Voiceover: {Path(actual_audio).name} ({audio_seconds:.1f}s -> {duration_frames} frames)")

    # 3. Map beats -> real images; stage images + audio into Remotion public/.
    picks = _pick_beat_visuals(beats, vis, brief=plan.get("visual_brief"))
    prop_beats: list[dict] = []
    for i, ((src, kind), b) in enumerate(zip(picks, beats)):
        image_url = ""
        video_url = ""
        image_fit = "cover"
        if src and kind == "video":
            staged = public_slug / f"beat_{i}.mp4"
            shutil.copy(src, staged)
            video_url = f"generated/{slug}/beat_{i}.mp4"
        elif src:
            # Logos contained on a branded card (cover would stretch them); photos cover.
            if kind == "logo":
                image_fit = "contain"
            ext = Path(src).suffix.lower() or ".jpg"
            staged = public_slug / f"beat_{i}{ext}"
            shutil.copy(src, staged)
            image_url = f"generated/{slug}/beat_{i}{ext}"
        prop_beats.append({
            "image_url": image_url,
            "video_url": video_url,
            "is_video": bool(video_url),
            "image_fit": image_fit,
            "caption": _short_caption(b.get("narration", ""), headline, i),
            "narration": b.get("narration", ""),
        })
    shutil.copy(actual_audio, public_slug / "narration.wav")
    n_vid = sum(1 for pb in prop_beats if pb["is_video"])
    n_img = sum(1 for pb in prop_beats if pb["image_url"])
    print(f"[3/7] Staged {n_vid} video + {n_img} image beats + narration to {public_slug.name}")

    # Frame-aware subtitles (proportional word timing -> stay synced to the voice).
    subs = _subs.build_subtitles(narration_text, audio_seconds, fps=30)
    sub_ok, sub_issues = _subs.qa_subtitles(subs, audio_seconds, fps=30)
    if not sub_ok:
        print(f"      [subtitles] QA warnings (non-blocking): {sub_issues[:3]}")

    # 4. Render NewsRecapVideo.
    _ensure_remotion_deps()
    raw_mp4 = out_dir / "final.mp4"
    props = {
        "headline": headline,
        "beats": prop_beats,
        "recap": plan.get("recap", {}) or {"title": headline, "bullets": []},
        "audio_url": f"generated/{slug}/narration.wav",
        "subtitles": subs,
        "brand_footer": "Powered by Your Brand",
        "kicker": kicker,
        "_durationInFrames": duration_frames,
    }
    # 2026-06-03 — operator HARD rule: NO em-dash anywhere audience-facing. Strip them
    # from the ENTIRE render-props (headline, beats/captions, recap, subtitles, kicker)
    # so nothing burned into the video carries an em-dash.
    from contentops.dashes import strip_emdash_deep
    props = strip_emdash_deep(props)
    props_path = out_dir / "remotion_props.json"
    props_path.write_text(json.dumps(props, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[4/6] Remotion rendering NewsRecapVideo ({duration_frames} frames)...")
    npx = shutil.which("npx") or "npx"
    cmd = [
        npx, "remotion", "render",
        "src/index.ts", "NewsRecapVideo",
        str(raw_mp4.absolute()),
        "--props", str(props_path.absolute()),
        "--codec", "h264",
        # Resource-constrained 8GB laptop: concurrency 1 + a long browser-setup
        # timeout. Concurrency 4 / the default 30s timeout fails to launch headless
        # Chrome under GPU/RAM pressure (verified 2026-05-30). Night-batch tolerates slow.
        "--concurrency", "1",
        "--timeout", "180000",
    ]
    t_render = time.time()
    r = subprocess.run(cmd, cwd=REMOTION_DIR, capture_output=True, text=True)
    render_s = time.time() - t_render
    if r.returncode != 0:
        print(f"      Remotion render FAILED in {render_s:.1f}s rc={r.returncode}")
        print((r.stderr or "")[-2500:])
        return 2
    print(f"      -> {raw_mp4.name} ({raw_mp4.stat().st_size:,} bytes, {render_s:.1f}s)")

    # 4b. Prepend the COVER as a 2s opening frame (operator 2026-06-02): cover at
    # frame 0 → every platform auto-uses it as the thumbnail; the voiceover (muxed
    # at the main video's 0) is pushed to t=2s so the video loads during the cover
    # hold. Best-effort — if the cover render or ffmpeg fails, ship the bare video.
    try:
        from contentops.remotion_util import render_cover_still, prepend_cover
        cover_png = out_dir / "cover_9x16.png"
        if render_cover_still(headline, kicker, cover_png):
            if prepend_cover(raw_mp4, cover_png, hold_s=2.0):  # 2s hold so the cover is actually SEEN (matches audio_seconds += 2.0 + log below)
                audio_seconds += 2.0   # video is now 2s longer (cover hold)
                print(f"[4b/6] Cover prepended (2s hold) — frame 0 is the cover, voice starts at 2s")
            else:
                print("[4b/6] cover prepend (ffmpeg) failed — shipping video without baked cover")
        else:
            print("[4b/6] cover render failed — shipping video without baked cover")
    except Exception as ex:
        print(f"[4b/6] cover step skipped ({type(ex).__name__}: {ex})")

    # 5. Thumbnail + GIF previews (now taken from the cover-prepended video).
    thumb_path, gif_path = _export_previews(raw_mp4, out_dir, audio_seconds)
    if thumb_path:
        print(f"[5/6] Thumbnail: {thumb_path}")
    if gif_path:
        print(f"      GIF: {gif_path}")
    if not thumb_path and not gif_path:
        print("[5/6] ffmpeg unavailable -- no thumbnail/GIF")

    # 6. Content QA gate (mechanical: file / duration / aspect / audio / visual-quality).
    #    The visual-quality check samples 5 frames and rejects dark/flat renders, so a
    #    black or broken video never reaches the approval queue.
    from contentops import qa_gate
    # Feed the intended subject + the actual narration so the gate can veto an
    # off-topic render (the 0/10 regression), not just a technically-broken one.
    qa = qa_gate.score_render(
        raw_mp4,
        topic=args.topic,
        spoken_text=qa_gate.spoken_from_plan(plan),
    )
    status = "ready_for_review" if qa.decision in ("auto_pass", "human_review") else "qa_failed"
    # VISUAL-RELEVANCE GATE (2026-06-04): mechanical QA can't see that the clips are
    # off-topic. Block publish if the visual director judged the video incoherent /
    # the chosen clips don't match the story (the escalator-clip failure).
    rel = plan.get("relevance") or {}
    rel_overall = int(rel.get("overall", 100))
    rel_floor = int(os.environ.get("NEWS_RELEVANCE_FLOOR", "60"))
    if rel_overall < rel_floor:
        status = "qa_failed"
        offbeats = [f"#{i+1}({b.get('why','')})" for i, b in enumerate(rel.get("beats") or []) if not b.get("ok")]
        print(f"[6/7] QA {qa.score}/100 BUT visual-relevance {rel_overall}/100 < {rel_floor} "
              f"-> status=qa_failed (off-topic beats: {', '.join(offbeats) or 'low overall'})")
    else:
        print(f"[6/7] QA {qa.score}/100 decision={qa.decision} | relevance {rel_overall}/100 -> status={status}")
    for n in qa.notes[:4]:
        print(f"       - {n}")

    # 7. Caption + payload (never auto-posts; status set by QA).
    caption = _build_caption(plan)
    (out_dir / "caption.md").write_text(caption, encoding="utf-8")
    payload = {
        "kind": "news_recap_video",
        "topic": args.topic,
        "headline": headline,
        "status": status,
        "auto_post": False,
        "final_mp4": str(raw_mp4),
        "thumbnail_png": str(thumb_path) if thumb_path else "",
        "preview_gif": str(gif_path) if gif_path else "",
        "duration_seconds": round(audio_seconds, 1),
        "fps": 30,
        "source_urls": plan.get("source_urls", []),
        "qa": qa.to_dict(),
    }
    (out_dir / "post_payload.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[7/7] Caption ({len(caption)} chars) + payload (status={status}, auto_post=false)")

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s. Output: {out_dir}")
    print(f"  Video:     {raw_mp4}")
    print(f"  Thumbnail: {thumb_path or '(none)'}  <- READ this PNG to JUDGE the video (don't trust metadata)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
