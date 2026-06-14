# ContentOps

**A local-first, AI-assisted pipeline for researching, scripting, producing, and (optionally) publishing short-form social content — runnable end-to-end against a local LLM, with paid cloud APIs strictly opt-in.**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![CI](https://github.com/Masoud-Masoori/contentops/actions/workflows/ci.yml/badge.svg)](https://github.com/Masoud-Masoori/contentops/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

ContentOps watches the sources you care about, scores what's worth making, drafts
the script, renders a video + cover, and drops the result into a **review queue**.
Nothing is posted to a live account unless you explicitly turn posting on — and a
one-file kill switch can halt all publishing instantly.

> ⚠️ **Posting is OFF by default.** Out of the box ContentOps produces drafts for
> you to review. Publishing to real social accounts is opt-in, rate-limited, and
> killable. See [Publishing & responsible use](#publishing--responsible-use).

---

## Why it exists

Most "AI content" tooling is a thin wrapper around a paid API and a black-box
posting service. ContentOps is the opposite:

- **Local-first.** The default LLM endpoint is `http://localhost:8080/v1` — point
  it at llama.cpp, vLLM, or Ollama and it costs nothing per run. Cloud models
  (Anthropic, OpenAI, Gemini, Perplexity) are **fallbacks you opt into**, never
  the default.
- **Human-in-the-loop.** The pipeline produces to a review queue. You approve;
  then — and only then — it can publish.
- **Transparent.** Plain Python, SQLite, YAML config, and a local dashboard. No
  account required, no telemetry, nothing phoning home.
- **Yours to run.** Apache-2.0. Self-host the whole thing.

---

## How it works

```
  ┌──────────┐   ┌────────┐   ┌──────────────┐   ┌─────────┐   ┌──────────┐   ┌─────────────┐
  │  SCRAPE  │──▶│  SCORE │──▶│ VIRAL DETECT │──▶│ SCRIPT  │──▶│ PRODUCE  │──▶│   REVIEW    │
  │ RSS / IG │   │  LLM   │   │  heuristics  │   │  LLM    │   │ video +  │   │   QUEUE     │
  │ creators │   │ rank   │   │  + patterns  │   │ + hook  │   │  cover   │   │ (you approve)│
  └──────────┘   └────────┘   └──────────────┘   └─────────┘   └──────────┘   └──────┬──────┘
                                                                                      │ opt-in
                                                                                      ▼
                                                                              ┌──────────────┐
                                                                              │   PUBLISH    │
                                                                              │ browser auto │
                                                                              │ or Postiz    │
                                                                              │ (kill-switch)│
                                                                              └──────────────┘
```

The autonomous loop (`contentops run`) is an **observe → plan → render → QA →
dispatch** cycle. Dispatch is gated by `AUTOPOST_ENABLED` and the kill switch, so
a cycle with posting off simply fills the review queue.

---

## Quickstart

### Prerequisites

- **Python 3.11+**
- **A local OpenAI-compatible LLM server** (recommended), e.g.
  [llama.cpp](https://github.com/ggml-org/llama.cpp) `server`, [vLLM](https://github.com/vllm-project/vllm),
  or [Ollama](https://ollama.com/). Or bring a cloud API key (opt-in).
- **Node.js 18+** — only if you want to render videos with the bundled
  [Remotion](https://www.remotion.dev/) template.

### Install

```bash
git clone https://github.com/Masoud-Masoori/contentops.git
cd contentops

python -m venv .venv
# Windows:        .venv\Scripts\activate
# macOS / Linux:  source .venv/bin/activate

pip install -e .
```

### Configure

```bash
cp .env.example .env
```

Open `.env` and set your LLM endpoint. The defaults already assume a local server
on `localhost:8080`, so if that's running you may not need to change anything.
Everything else in `.env` is optional. (See [Configuration](#configuration).)

### Verify

```bash
contentops health
```

This checks your LLM endpoint and reports what's reachable.

### First run

```bash
# Pull fresh items for a niche, then score them
contentops scrape cybersecurity
contentops score cybersecurity --limit 20

# See what came back
contentops list-items

# Run one autonomous cycle (produces to the review queue; posts nothing)
contentops run
```

### Dashboard

```bash
contentops dashboard          # serves on http://127.0.0.1:4008
```

The dashboard is a local control panel: browse scored items, preview and approve
drafts, manage the posting schedule, and flip the kill switch.

---

## The CLI

`contentops --help` lists everything. The commands you'll actually use:

| Command | What it does |
|---|---|
| `health` | Check the LLM endpoint and environment |
| `scrape <niche>` | Pull fresh items for a niche (see `niches.yaml`) |
| `score <niche> [--limit N] [--rescore]` | LLM-rank scraped items |
| `list-items` / `list-scripts` | Inspect what's in the database |
| `show-script <id>` | Print a generated script |
| `run` | One autonomous cycle: observe → plan → render → QA → (gated) dispatch |
| `watch [--interval-minutes N]` | Run cycles on a loop |
| `produce-item <item_id> [--publish] [--platforms ...] [--lane ...]` | Render a specific item |
| `influencers-watch` | Check tracked creators for new videos |
| `list-patterns` | Show patterns learned from influencer videos |
| `harvest-creator <handle>` / `show-profile <handle>` | Study a creator's style |
| `alerts` | Recent pipeline alerts |
| `queue-status` | Review-queue / production-queue state |
| `dashboard [--host H] [--port P]` | Launch the local web dashboard |

> Some legacy commands (`script`, `produce-next`, `produce-all`) are **deprecated**
> and exit with a pointer to their replacements — the real pipeline lives behind
> `run` / `watch` / `produce-item`.

---

## Configuration

| File | Purpose | Tracked? |
|---|---|---|
| `.env` | Secrets + endpoints. Copy from `.env.example`. | **No** (gitignored) |
| `contentops/config/niches.yaml` | Niches and their scrape keywords/sources | Yes |
| `contentops/config/influencers.yaml` | Creators to learn from | Yes |
| `data/` | All runtime state, media, DB, credentials | **No** (gitignored — see [`data/README.md`](data/README.md)) |

Start with `.env.example` — it's commented and only ~20 lines matter; the rest are
advanced tuning knobs with sane defaults. To add a topic, edit `niches.yaml`.

---

## Publishing & responsible use

ContentOps can publish in two ways, both **optional**:

1. **Browser automation** — drives an already-logged-in Chrome profile you
   control, so it uses your normal session instead of a paid platform API.
2. **[Postiz](https://github.com/gitroomhq/postiz-app)** — if you self-host Postiz,
   ContentOps can hand finished posts to it. Entirely optional.

**You are responsible for how you use this.** Automating posts can violate a
platform's Terms of Service and can get accounts rate-limited or banned. Before
you enable publishing:

- Posting is gated by `AUTOPOST_ENABLED=0` (off) in `.env`. You must set it to `1`.
- The file `data/SOCIAL_KILL_SWITCH` halts **all** posting the instant it exists.
  Create it to stop everything; delete it (or use the dashboard's "Lift halt"
  button) to resume.
- Respect each platform's automation rules, rate limits, and disclosure
  requirements. Don't use this to spam, impersonate, or deceive.

The maintainers provide this tool for legitimate, authorized use on accounts you
own or are permitted to operate. Use it accordingly.

---

## Video rendering (optional)

The animated/video lanes use a [Remotion](https://www.remotion.dev/) template
that ships in the repo at
`data/remotion_renders/openai-security-explainer/`. To render:

```bash
cd data/remotion_renders/openai-security-explainer
npm install          # pulls Remotion + deps (node_modules is gitignored)
```

The Python video commands then drive it. Text-to-speech for the narrated lane can
use a self-hosted [F5-TTS](https://github.com/SWivid/F5-TTS) service — point
`F5_VOICE_REF` in `.env` at a short reference clip you supply. Both are optional;
the text/script pipeline runs without them.

---

## Project layout

```
contentops/            # the package
  __main__.py          # the CLI (typer)
  agentic/             # the observe→plan→render→QA→dispatch loop
  config/              # niches.yaml, influencers.yaml
  scrapers/            # RSS + creator scrapers
  social/              # publishing backends (browser / Postiz)
  dashboard/           # FastAPI local control panel
scripts/               # standalone helpers (make_cover, post_now, status, ...)
services/              # long-running service entrypoints
tests/                 # pytest suite
data/                  # runtime state — gitignored (see data/README.md)
```

---

## Contributing

Issues and PRs welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). The short version:
be surgical, never commit secrets or anything under `data/`, and don't add code
paths that bypass the posting safety gates. The tool originated on Windows; help
making the launchers and paths first-class on macOS/Linux is especially welcome.

## License

[Apache License 2.0](LICENSE). Some bundled/optional components (Remotion, model
weights you supply, platform integrations) carry their own licenses and terms —
see [NOTICE](NOTICE).
