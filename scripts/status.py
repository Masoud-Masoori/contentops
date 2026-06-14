"""Run anytime to see ContentOps status — useful for "what's posting now?" checks."""
import json
import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

print("="*70)
print(f"ContentOps Status  -  {datetime.datetime.now().isoformat(timespec='seconds')}")
print("="*70)

# Posts today
log_path = ROOT / "data" / "post_log.jsonl"
today = datetime.date.today().isoformat()
posts_today: dict[str, list[dict]] = {}
total_today = 0
if log_path.exists():
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("posted_at", "").startswith(today) and r.get("status") == "posted":
                plat = r.get("platform", "?")
                posts_today.setdefault(plat, []).append(r)
                total_today += 1
        except Exception:
            continue

CAPS = {"x": 50, "tiktok": 5, "instagram": 8, "linkedin": 1, "threads": 10, "youtube": 3}
print(f"\nPOSTS TODAY: {total_today}")
for plat, cap in CAPS.items():
    n = len(posts_today.get(plat, []))
    pct = "" if cap == 0 else f" ({n*100//cap}%)"
    bar = "#" * min(n, 20) + "." * max(0, min(cap, 20) - n)
    print(f"  {plat:>9}: {n:>2}/{cap:>2}  [{bar}]{pct}")

# Last 5 posts
print(f"\nLAST 5 POSTS:")
all_posts = []
if log_path.exists():
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("status") == "posted":
                all_posts.append(r)
        except Exception:
            continue
for r in all_posts[-5:]:
    print(f"  {r.get('posted_at','')} | {r.get('platform','?'):>9} | item#{r.get('item_id','?')} | {r.get('post_url','')[:60]}")

# Recent renders
renders_dir = ROOT / "data" / "renders"
print(f"\nRENDERED VIDEOS IN data/renders/:")
for d in sorted(renders_dir.glob("explainer_*"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
    final = d / "final.mp4"
    if final.exists():
        age_min = (datetime.datetime.now().timestamp() - final.stat().st_mtime) / 60
        print(f"  {d.name:<30}  {final.stat().st_size:>10,} bytes  {age_min:.0f}m ago")

# Kill switch + autopost
print(f"\nFLAGS:")
import os
print(f"  AUTOPOST_ENABLED env: {os.environ.get('AUTOPOST_ENABLED', '(unset)')}")
kill_path = ROOT / "data" / "SOCIAL_KILL_SWITCH"
print(f"  SOCIAL_KILL_SWITCH file: {'PRESENT (posting halted)' if kill_path.exists() else 'absent'}")

# OAuth token state
print(f"\nCLAUDE OAUTH:")
try:
    creds = Path.home() / ".claude" / ".credentials.json"
    c = json.loads(creds.read_text(encoding="utf-8"))
    exp_ms = c["claudeAiOauth"]["expiresAt"]
    delta = exp_ms / 1000 - datetime.datetime.now().timestamp()
    status = "VALID" if delta > 0 else "EXPIRED"
    expiry = datetime.datetime.fromtimestamp(exp_ms / 1000)
    print(f"  status: {status}, expires {expiry}, delta {delta/3600:.1f}h")
except Exception as ex:
    print(f"  error: {ex}")
