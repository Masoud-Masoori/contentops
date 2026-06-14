"""contentops CLI.

Usage examples:
    python -m contentops health
    python -m contentops scrape AI
    python -m contentops score AI
    python -m contentops script AI --limit 2
    python -m contentops list-items --niche AI
    python -m contentops list-scripts
    python -m contentops show-script 3
"""
from __future__ import annotations

import json

import typer
from rich.console import Console
from rich.table import Table

from . import (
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
# 3-lane cleanup (commit aa918b4); their imports + call-sites were left dangling
# here, breaking `python -m contentops <cmd>`. The full pipeline now lives in
# contentops.agentic (OODA loop); per-lane writers author their own scripts. The
# run/watch commands below shell out to the agentic entry-point; script/produce-*
# print pointers instead of importing deleted modules.
import subprocess as _sp
import sys as _sys
from pathlib import Path as _Path


def _agentic_cmd(max_cycles: int = 1) -> list[str]:
    root = _Path(__file__).resolve().parents[1]
    py = root / ".venv" / "Scripts" / "python.exe"
    return [str(py if py.exists() else _sys.executable),
            "-m", "contentops.agentic", "run", "--max-cycles", str(max_cycles)]

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)
console = Console()


@app.command()
def health() -> None:
    """Check LLM endpoint reachability."""
    ok = llm.health()
    console.print(f"LLM endpoint: [{'green' if ok else 'red'}]{llm.BASE_URL}[/] -> {'OK' if ok else 'FAIL'}")
    console.print(f"Model alias:  {llm.MODEL}")


@app.command()
def scrape(niche: str = typer.Argument(..., help="Niche name from niches.yaml")) -> None:
    """Scrape all sources for a niche and write new items to SQLite."""
    matched, inserted = scraper.scrape_niche(niche)
    console.print(f"[bold]{niche}[/]: {matched} items matched keywords, {inserted} new (after dedup)")


@app.command()
def score(
    niche: str = typer.Argument(..., help="Niche to score"),
    limit: int = typer.Option(30, help="Max items to score in this pass"),
    rescore: bool = typer.Option(False, "--rescore", help="Also re-apply current rubric to already-scored rows"),
) -> None:
    """Score unscored items for a niche using the local LLM."""
    n = signals.score_niche(niche, limit=limit, rescore=rescore)
    console.print(f"[bold]{niche}[/]: scored {n} items{' (incl. rescored)' if rescore else ''}")


@app.command()
def script(
    niche: str = typer.Argument(..., help="Niche to generate scripts for"),
    limit: int = typer.Option(3, help="Number of top items to script"),
    min_score: float = typer.Option(70.0, help="Only script items above this score"),
    platform: str = typer.Option("tiktok", help="Target platform"),
) -> None:
    """[deprecated] Script writing moved into the per-lane pipelines."""
    console.print("[yellow]deprecated[/]: scripts.generate_for_niche was removed in the "
                  "3-lane cleanup. Scripts are now authored at render time by the per-lane "
                  "pipelines: scripts/make_news_video.py --topic <t> or "
                  "scripts/make_diagram_video.py --topic <t>.")
    raise typer.Exit(code=2)


@app.command("list-items")
def list_items(
    niche: str = typer.Option(None, help="Filter by niche"),
    limit: int = typer.Option(20),
) -> None:
    """List recent scraped items."""
    rows = db.list_items(niche=niche, limit=limit)
    t = Table(show_lines=False)
    t.add_column("id", justify="right")
    t.add_column("niche")
    t.add_column("source")
    t.add_column("score", justify="right")
    t.add_column("status")
    t.add_column("title", overflow="fold", max_width=70)
    for r in rows:
        t.add_row(
            str(r["id"]),
            r["niche"],
            r["source"][:20],
            f"{r['score']:.0f}" if r["score"] is not None else "—",
            r["status"],
            r["title"],
        )
    console.print(t)


@app.command("list-scripts")
def list_scripts(limit: int = 20) -> None:
    """List recent generated scripts."""
    rows = db.list_scripts(limit=limit)
    t = Table(show_lines=False)
    t.add_column("id", justify="right")
    t.add_column("item")
    t.add_column("niche")
    t.add_column("platform")
    t.add_column("duration", justify="right")
    t.add_column("status")
    t.add_column("hook", overflow="fold", max_width=60)
    for r in rows:
        t.add_row(
            str(r["id"]),
            str(r["item_id"]),
            r["niche"],
            r["platform"],
            f"{r['duration_sec']}s",
            r["status"],
            r["hook"],
        )
    console.print(t)


@app.command("show-script")
def show_script(script_id: int) -> None:
    """Print one script in full."""
    rows = db.list_scripts(limit=500)
    row = next((r for r in rows if r["id"] == script_id), None)
    if not row:
        console.print(f"[red]no script id={script_id}[/]")
        raise typer.Exit(1)
    console.print(f"[bold cyan]Script {row['id']}[/] — item {row['item_id']}, {row['platform']}, {row['duration_sec']}s")
    console.print(f"[bold]Title:[/]    {row['item_title']}")
    console.print(f"[bold]URL:[/]      {row['url']}")
    console.print()
    console.print(f"[bold yellow]Hook:[/]\n{row['hook']}\n")
    console.print(f"[bold yellow]Body:[/]\n{row['body']}\n")
    console.print(f"[bold yellow]CTA:[/]\n{row['cta']}\n")
    console.print(f"[bold yellow]Caption:[/]\n{row['caption']}\n")
    hashtags = json.loads(row["hashtags"] or "[]")
    console.print(f"[bold yellow]Hashtags:[/]\n{' '.join('#' + h for h in hashtags)}")


@app.command()
def run(
    scripts_per_niche: int = typer.Option(3, help="Scripts to generate per niche"),
    min_score: float = typer.Option(70.0, help="Minimum LLM score for script generation"),
    no_influencers: bool = typer.Option(False, help="Skip influencer refresh this pass"),
) -> None:
    """Run the FULL pipeline once via the agentic OODA loop (observe→plan→render→QA→dispatch)."""
    console.print("[bold]contentops run[/] → agentic OODA loop (1 cycle). "
                  "NOTE: this can dispatch to live socials (subject to kill switch + caps).")
    rc = _sp.call(_agentic_cmd(max_cycles=1))
    raise typer.Exit(code=rc)


@app.command("produce-item")
def cmd_produce_item(
    item_id: int = typer.Argument(..., help="scraped_items.id to produce (the 'key' for one item)"),
    publish: bool = typer.Option(False, "--publish", help="Post immediately after rendering"),
    platforms: str = typer.Option(
        "linkedin,instagram,youtube,tiktok,x",
        help="Comma-separated platforms to post to when --publish is set",
    ),
    lane: str = typer.Option(None, "--lane", help="Force a lane (news|education|security|...) instead of the classifier"),
) -> None:
    """Build the full video (script→voice→video→cover) for ONE hand-picked scraped item,
    then optionally post it. This is the backend for the dashboard's per-item 'Produce & Post'."""
    from .produce_item import produce_item

    plats = tuple(p.strip() for p in platforms.split(",") if p.strip())
    res = produce_item(item_id, publish=publish, platforms=plats if publish else None, override_lane=lane)
    console.print_json(data=res)
    raise typer.Exit(code=0 if res.get("ok") else 1)


@app.command()
def watch(
    interval_minutes: int = typer.Option(60, help="Minutes between passes"),
    scripts_per_niche: int = typer.Option(3),
    min_score: float = typer.Option(70.0),
) -> None:
    """Loop, running the agentic pipeline every N minutes. Ctrl+C to stop."""
    import time as _time
    console.print(f"[bold]contentops watch[/] → agentic loop every {interval_minutes}m. Ctrl+C to stop.")
    while True:
        _sp.call(_agentic_cmd(max_cycles=1))
        _time.sleep(max(60, interval_minutes * 60))


@app.command()
def influencers_watch() -> None:
    """Scan all configured creators for new videos and extract patterns."""
    results = influencers.watch_all()
    t = Table()
    t.add_column("creator")
    t.add_column("new videos", justify="right")
    t.add_column("patterns extracted", justify="right")
    for r in results:
        t.add_row(r["creator"], str(r["new_videos"]), str(r["patterns_extracted"]))
    console.print(t)


@app.command("list-patterns")
def list_patterns(limit: int = 10) -> None:
    """List learned patterns from influencer videos."""
    ps = influencers.list_patterns(limit=limit)
    for p in ps:
        console.print(f"[bold cyan]{p['creator']}[/] — [link={p['url']}]{p['title'][:80]}[/]")
        pat = p.get("pattern", {})
        if isinstance(pat, dict):
            for k, v in pat.items():
                console.print(f"  [yellow]{k}:[/] {v}")
        console.print()


@app.command()
def alerts(limit: int = 10) -> None:
    """Show recent viral-detection alerts."""
    rows = viral.recent_alerts(limit=limit)
    for a in rows:
        t = a.get("payload", {}).get("title") or a.get("payload", {}).get("normalized") or "?"
        console.print(f"[red]{a['kind']}[/] [dim]{a['at']}[/] {str(t)[:90]}")


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(4008),
) -> None:
    """Launch the FastAPI dashboard at http://host:port."""
    import uvicorn

    uvicorn.run("contentops.dashboard.server:app", host=host, port=port, reload=False)


@app.command("harvest-creator")
def cmd_harvest_creator(
    handle: str = typer.Argument(..., help="Instagram handle WITHOUT the @"),
    max_posts: int = typer.Option(12, help="Max recent reels to harvest this run"),
) -> None:
    """Scrape one IG creator's reels, transcribe + analyze + build a profile."""
    r = creator_harvest.harvest_creator(handle, max_posts=max_posts)
    console.print(r)


@app.command("update-skills")
def cmd_update_skills(
    creators: str = typer.Option(
        None,
        help="Comma-separated handles to include; defaults to all tracked",
    ),
) -> None:
    """Append learned patterns into scene-generation / voice-direction / edit-choreography / video-production SKILL.md files."""
    handles = [h.strip() for h in creators.split(",")] if creators else skill_updater.list_tracked_creators()
    if not handles:
        console.print("[red]no tracked creators. Run harvest-creator first.[/]")
        raise typer.Exit(1)
    res = skill_updater.update_skills(handles)
    for skill, r in res.items():
        console.print(f"[bold cyan]{skill}[/]")
        for t in r["touched"]:
            status = "changed" if t.get("changed") else ("created" if t.get("created") else ("MISSING" if t.get("missing") or t.get("missing_parent") else "unchanged"))
            console.print(f"  {t['path']}  [dim]{status}[/]")


@app.command("show-profile")
def cmd_show_profile(handle: str) -> None:
    """Print a creator profile JSON."""
    p = creator_harvest.load_profile(handle)
    if not p:
        console.print(f"[red]no profile for @{handle}. Run harvest-creator {handle} first.[/]")
        raise typer.Exit(1)
    import json as _j
    console.print_json(data=p)


@app.command("produce-next")
def cmd_produce_next(
    creator: str = typer.Option(None, help="Creator handle to use as style reference (default: all tracked)"),
    timeout: int = typer.Option(1800, help="Max seconds for Claude to finish one production"),
) -> None:
    """[deprecated] Production folded into the agentic render leg."""
    console.print("[yellow]deprecated[/]: produce.produce_one was removed in the 3-lane "
                  "cleanup. Use [bold]contentops run[/] (agentic render+dispatch) instead.")
    raise typer.Exit(code=2)


@app.command("produce-all")
def cmd_produce_all(
    creator: str = typer.Option(None, help="Creator handle to use as style reference"),
) -> None:
    """[deprecated] Production folded into the agentic render leg."""
    console.print("[yellow]deprecated[/]: produce.produce_all_pending was removed in the "
                  "3-lane cleanup. Use [bold]contentops run[/] (agentic) instead.")
    raise typer.Exit(code=2)


@app.command("queue-status")
def cmd_queue_status() -> None:
    """Show production queue state."""
    s = production_queue.status_summary()
    console.print(s)
    pending = production_queue.pending_ids()
    if pending:
        console.print(f"[bold]pending script ids:[/] {pending}")


if __name__ == "__main__":
    app()
