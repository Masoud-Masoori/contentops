# Contributing to ContentOps

Thanks for your interest! ContentOps is Apache-2.0 licensed and contributions
are welcome.

## Ground rules

- **Be surgical.** Keep PRs focused on one change. Match the surrounding style.
- **No secrets, ever.** Never commit `.env`, API keys, cookies, browser
  profiles, or anything under `data/` (it is gitignored wholesale — the only
  tracked exception is the Remotion template under
  `data/remotion_renders/openai-security-explainer/`).
- **Respect the safety model.** Posting to live accounts is opt-in and gated by
  a kill switch. Don't add code paths that bypass `AUTOPOST_ENABLED` or the
  `data/SOCIAL_KILL_SWITCH` halt.

## Dev setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     |  macOS/Linux: source .venv/bin/activate
pip install -e .
cp .env.example .env        # then edit .env to point at your local LLM
contentops health           # should report your LLM endpoint reachable
```

## Before you open a PR

1. **Compile cleanly:**
   ```bash
   python -m compileall -q contentops scripts services
   ```
2. **CLI still imports:**
   ```bash
   contentops --help
   ```
3. **Run any tests you touched:**
   ```bash
   python -m pytest -q        # if pytest is installed
   ```
4. Describe *what* changed and *why* in the PR. If it touches publishing,
   describe how you verified nothing posts without explicit opt-in.

## Good first issues

- Add a new scraper source type in `contentops/scrapers/`.
- Add a publishing recipe for another platform in `browser_publisher.py`.
- Improve cross-platform support (the tool originated on Windows; help us make
  the launchers and paths first-class on macOS/Linux).
- Documentation fixes.

## Reporting security issues

Please do not open public issues for security-sensitive reports (e.g. a way to
leak credentials). Open a private security advisory on the repository instead.
