# data/

This directory holds **runtime state** — scraped items, the SQLite database,
generated media, learned patterns, logs, browser jobs, approval queues, and
local credentials. **It is gitignored wholesale.** Nothing here is tracked by
git except:

- `data/README.md` (this file)
- `data/remotion_renders/openai-security-explainer/` — the Remotion render
  template (TypeScript/React) that the video layer uses. It ships with the repo
  so rendering works out of the box. Its `node_modules/` and `out/` are ignored.

Everything else under `data/` is created on demand the first time you run the
pipeline. You do not need to create it manually.

## What gets created here at runtime

| Path | Purpose |
|---|---|
| `data/contentops.db` | SQLite — scraped items + scripts |
| `data/settings.json` | Dashboard settings (auto-created; safe defaults if absent) |
| `data/viral_queue/*.json` | Items flagged by the viral detector |
| `data/learned_patterns/*.json` | Patterns extracted from influencer videos |
| `data/renders/` | Rendered videos / covers |
| `data/motion_diagram_approval_queue/<id>/` | Renders awaiting your approval |
| `data/browser_jobs/` | Queued browser-automation post jobs |
| `data/alerts.jsonl`, `data/post_log.jsonl` | Append-only logs |
| `data/influencer_watermarks.json` | Last-seen video per creator (dedupe state) |

## Optional config you can create

These are **opt-in** features; the tool runs without them.

- **`data/inspiration_sources.yaml`** — source list for the Instagram
  inspiration scraper. See `contentops/scrapers/instagram_inspiration.py` for
  the expected schema before creating it.
- **`data/assets/voices/*.wav`** — short reference clips for F5-TTS voice
  cloning (you supply these). Point `F5_VOICE_REF` in `.env` at one.

## Safety switches that live here

- **`data/SOCIAL_KILL_SWITCH`** — if this file exists, all posting is halted
  immediately, regardless of other settings. Create it to stop everything;
  delete it (or use the dashboard "Lift halt" button) to resume.
