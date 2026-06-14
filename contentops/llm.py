"""LLM routing — two-tier provider system.

  Creative tier  (scripts, hooks, video scene prompts):
    Provider: controlled by LLM_PROVIDER env
      - "claude_code_cli"  — uses operator's Claude Code subscription via the
                             CLI binary. Counts against subscription, NOT
                             per-token API billing. 2026-05-13: this is the
                             default after operator chose subscription path.
      - "anthropic"        — direct API via sk-ant-api03-... key
      - "openai"           — Gemini or local llama-server via OpenAI-compat
    Model: LLM_MODEL (default claude-opus-4-6 for high-quality creative work)
    Used by: scripts.py, hooks.py

  Mechanical tier  (signals, influencer patterns, creator harvest, scoring):
    Provider: Gemini via OpenAI-compat endpoint, or local llama-server
    Model: MECHANICAL_LLM_MODEL (default gemini-2.5-flash)
    Used by: signals.py, creator_harvest.py, influencers.py

Callers import chat_json() for creative work.
For mechanical work, callers import chat_json_fast().
Falls back gracefully: if mechanical endpoint unreachable, uses creative client.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# 2026-05-28 — CWD-independent .env loading. The previous `load_dotenv(override=True)`
# (no path) used the current working directory, which depends on how this module
# is imported. Launching the dashboard from outside contentops-core/ silently
# loaded no .env and fell back to the stale 8090 default — producing the
# "LLM: DOWN" red badge in the dashboard even when llama-server was healthy.
# Explicit path resolves from contentops/llm.py → parents[1] = contentops-core/
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)

# ── Creative tier (Sonnet / Opus / Gemini / Claude CLI) ──────────────────────
PROVIDER   = os.getenv("LLM_PROVIDER", "openai")   # "claude_code_cli" | "anthropic" | "openai"
MODEL      = os.getenv("LLM_MODEL", "claude-opus-4-8")
# Hero reasoning model (story + visual brief) — Opus 4.8 on flat-rate Max ($0/call).
# Env-tunable: CONTENTOPS_OPUS_MODEL=claude-opus-4-6 to dial back. (4.8 is the one
# good change carried from the excluded commit, WITHOUT its voice regression.)
OPUS_MODEL = os.getenv("CONTENTOPS_OPUS_MODEL", "claude-opus-4-8")
# 2026-05-28 — default changed 8090 → 8080. Operator's machine (RTX 4060 Laptop
# 8GB VRAM) shares one llama-server at :8080 with SisterProject to avoid OOM; the :8090
# dedicated instance was retired 2026-05-20. .env overrides this anyway.
BASE_URL   = os.getenv("LLM_BASE_URL", "http://localhost:8080/v1")
CLIENT_TIMEOUT_S = float(os.getenv("CONTENTOPS_LLM_TIMEOUT_S", "90"))
# API key: use ANTHROPIC_API_KEY only when provider is anthropic; otherwise LLM_API_KEY
if PROVIDER == "anthropic":
    API_KEY = os.getenv("ANTHROPIC_API_KEY") or os.getenv("LLM_API_KEY", "local")
else:
    API_KEY = os.getenv("LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY", "local")

# Claude Code CLI path (used when PROVIDER=claude_code_cli).
# 2026-05-13 - operator confirmed they want to leverage their Claude
# subscription rather than pay-per-API. Their OAuth token lives in
# ~/.claude/.credentials.json and is consumed by the Claude Code CLI.
CLAUDE_BIN = os.getenv(
    "CLAUDE_BIN",
    str(Path.home() / ".local" / "bin" / "claude.exe") if os.name == "nt"
    else "/usr/bin/claude",
)
CLAUDE_EFFORT = os.getenv("CLAUDE_EFFORT", "high")   # low | medium | high
CLAUDE_TIMEOUT_S = int(os.getenv("CLAUDE_TIMEOUT_S", "300"))

# ── Mechanical tier (Gemini / local) ─────────────────────────────────────────
MECH_BASE  = os.getenv("MECHANICAL_LLM_BASE_URL",
                        "https://generativelanguage.googleapis.com/v1beta/openai/")
MECH_MODEL = os.getenv("MECHANICAL_LLM_MODEL", "gemini-2.5-flash")
MECH_KEY   = os.getenv("GEMINI_API_KEY") or os.getenv("LLM_API_KEY", "local")

# Build creative client based on provider
_ant_client = None
_creative_oai = None
if PROVIDER == "anthropic":
    import anthropic as _ant
    _ant_client = _ant.Anthropic(api_key=API_KEY)
elif PROVIDER == "claude_code_cli":
    # No persistent client - we spawn a fresh CLI subprocess per call.
    # Verify the binary exists at import time so we fail fast.
    if not Path(CLAUDE_BIN).exists():
        # Don't raise - allow caller to fall back to openai path if env is misconfigured
        import warnings
        warnings.warn(
            f"LLM_PROVIDER=claude_code_cli but CLAUDE_BIN not found at "
            f"{CLAUDE_BIN}. Calls will raise FileNotFoundError. Set CLAUDE_BIN "
            f"env or run `where claude` to locate it.")
else:
    from openai import OpenAI as _OAI
    _creative_oai = _OAI(base_url=BASE_URL, api_key=API_KEY,
                         timeout=CLIENT_TIMEOUT_S, max_retries=0)

# Build mechanical client (OpenAI-compat, pointing at Gemini or local)
try:
    from openai import OpenAI as _MOAI
    _mech_client = _MOAI(base_url=MECH_BASE, api_key=MECH_KEY,
                         timeout=CLIENT_TIMEOUT_S, max_retries=0)
except Exception:
    _mech_client = None


# ── Qwen3 thinking-mode adjustment ────────────────────────────────────────────
# Qwen3 ships with thinking mode ENABLED by default. Output goes to
# `reasoning_content` and `content` is empty until reasoning finishes — which
# routinely exceeds short max_tokens budgets in scoring/classification calls,
# producing finish_reason="length" with empty content. The canonical fix is the
# `/no_think` directive appended to the system prompt (or last user turn).
# We append it automatically when MODEL or LLM_BASE_URL signals a local Qwen3
# llama-server. Other providers (Gemini, Anthropic) ignore the marker.
_LOCAL_QWEN3 = (
    ("qwen3" in MODEL.lower())
    or ("8090" in (BASE_URL or ""))
    or ("8080" in (BASE_URL or ""))
)


# ── Local llama-server self-heal ──────────────────────────────────────────────
# When the creative tier points at a LOCAL llama-server (Qwen3 on :8080) and that
# server is down, start it on demand instead of failing. This keeps ContentOps
# genuinely agentic (real Qwen) unattended rather than silently degrading to the
# next tier. Best-effort + idempotent: one start attempt per process; if it can't
# come up we fall through to the normal error/fallback path.
LLAMA_START_BAT = os.getenv("LLAMA_START_BAT", r"llama.cpp\llama_start.bat")
_LOCAL_BASE = ("127.0.0.1" in (BASE_URL or "")) or ("localhost" in (BASE_URL or ""))
_local_start_attempted = False


def _local_is_up(timeout: float = 3.0) -> bool:
    import requests
    try:
        url = str(BASE_URL).rstrip("/").rsplit("/v1", 1)[0] + "/health"
        return requests.get(url, timeout=timeout).status_code == 200
    except Exception:
        return False


def _ensure_local_up(wait_s: int = 150) -> bool:
    """Ensure the local llama-server is up, starting it once if not. No-op for
    remote providers. Returns True if up (already or after a successful start)."""
    global _local_start_attempted
    if not _LOCAL_BASE:
        return True
    if _local_is_up():
        return True
    if _local_start_attempted or not os.path.exists(LLAMA_START_BAT):
        return _local_is_up()
    _local_start_attempted = True
    try:
        subprocess.Popen(
            ["cmd", "/c", LLAMA_START_BAT, "nopause"],
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False
    import time as _t
    deadline = _t.time() + wait_s
    while _t.time() < deadline:
        _t.sleep(3)
        if _local_is_up():
            return True
    return False


def local_json(system: str, user: str, *, max_tokens: int = 80,
               temperature: float = 0.1) -> dict[str, Any]:
    """Cheap LOCAL-ONLY JSON completion (Qwen3 on :8080), bypassing the Opus/
    Gemini tiers. Auto-starts the local server if down. Used by per-item judges
    (e.g. the relevance gate). Returns {} on any failure so callers can fall back."""
    import requests
    if not _ensure_local_up():
        return {}
    base = str(BASE_URL).rstrip("/")
    sys_p = _adjust_system(
        system + "\n\nReturn ONLY a valid JSON object. No prose, no code fences."
    )
    try:
        r = requests.post(
            base + "/chat/completions",
            json={
                "model": os.getenv("LLM_MODEL", "local"),
                "messages": [
                    {"role": "system", "content": sys_p},
                    {"role": "user", "content": user},
                ],
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=CLIENT_TIMEOUT_S,
        )
        r.raise_for_status()
        msg = r.json()["choices"][0]["message"]
        raw = (msg.get("content") or msg.get("reasoning_content") or "").strip()
        return _strip_json_fences(raw)
    except Exception:
        return {}


def _adjust_system(system: str) -> str:
    if _LOCAL_QWEN3 and "/no_think" not in system and "/think" not in system:
        return f"{system} /no_think"
    return system


def _content_or_reasoning(msg) -> str:
    """Extract assistant text. If thinking mode slipped through and `content`
    is empty but `reasoning_content` is populated, surface the reasoning so
    callers don't get blank strings (degraded but recoverable)."""
    txt = (getattr(msg, "content", None) or "").strip()
    if txt:
        return txt
    # llama-server emits reasoning_content via __dict__ on the message object
    extra = getattr(msg, "model_extra", None) or {}
    reasoning = (extra.get("reasoning_content") or "").strip()
    return reasoning


def _claude_code_cli_call(system: str, user: str) -> str:
    """One-shot completion via the Claude Code CLI subprocess.

    Uses the operator's Claude Code OAuth token (sk-ant-oat01-...) loaded
    from ~/.claude/.credentials.json. Counts against subscription, NOT
    per-API billing.

    Per global CLAUDE.md "CLI RUNTIME EFFICIENCY RULES":
      - --bare: skip plugin sync, hooks, LSP, CLAUDE.md auto-discovery
      - --exclude-dynamic-system-prompt-sections: byte-stable prefix for
        ephemeral prompt cache hits (~10× cheaper input tokens)
      - --effort high: extended thinking for complex creative tasks
      - stdin for prompts > 4 kB: avoids Windows arg-marshaling limits
    """
    if not Path(CLAUDE_BIN).exists():
        raise FileNotFoundError(f"Claude CLI not found at {CLAUDE_BIN}")

    # Combine system + user into a single prompt (Claude CLI doesn't take a
    # separate --system flag; we lead with the system framing).
    full_prompt = f"## SYSTEM CONTEXT\n{system}\n\n## TASK\n{user}"

    # NOTE on --bare: 2026-05-13 discovery - `--bare` SKIPS loading OAuth
    # credentials from ~/.claude/.credentials.json. With --bare the CLI demands
    # ANTHROPIC_API_KEY env var (SDK key), which our subscription token isn't.
    # Without --bare the CLI loads OAuth credentials and works. We lose some
    # startup speed (~1-2s) but gain auth. The exclude-dynamic flag still
    # gives us prompt-cache stability across calls.
    cmd = [
        CLAUDE_BIN,
        "--model", MODEL,
        "--exclude-dynamic-system-prompt-sections",
        "--effort", CLAUDE_EFFORT,
        "-p",  # one-shot mode (prompt comes from stdin)
    ]
    # 2026-05-13 - Claude CLI prefers ANTHROPIC_API_KEY env over OAuth credentials
    # if both are present. Our ANTHROPIC_API_KEY is an OAuth token (sk-ant-oat01-),
    # not an SDK API key (sk-ant-api03-), so the CLI rejects it as "Invalid API key".
    # Strip it from the subprocess env so the CLI falls through to OAuth creds in
    # ~/.claude/.credentials.json.
    child_env = {k: v for k, v in os.environ.items()
                 if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    try:
        # 2026-05-13 - force UTF-8 encoding on stdin/stdout. Default on Windows
        # is cp1252 which crashes on common Unicode chars (arrows, em-dashes,
        # smart quotes, £/€). Opus output and JSON content routinely include
        # these so utf-8 is mandatory.
        proc = subprocess.run(
            cmd,
            input=full_prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLAUDE_TIMEOUT_S,
            env=child_env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Claude CLI timed out after {CLAUDE_TIMEOUT_S}s")
    if proc.returncode != 0:
        # Common failure: "Not logged in" - the OAuth access token expired.
        # Operator must run `claude /login` once to refresh; refresh token
        # in .credentials.json is then used to get a new access token.
        stderr_tail = (proc.stderr or proc.stdout or "")[-600:]
        if "logged in" in stderr_tail.lower() or "/login" in stderr_tail.lower():
            raise RuntimeError(
                "Claude CLI rejected request: OAuth token expired. "
                "Run `claude /login` once in a terminal to refresh, then retry."
            )
        raise RuntimeError(
            f"Claude CLI failed rc={proc.returncode}: {stderr_tail}"
        )
    return (proc.stdout or "").strip()


def _creative_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    if PROVIDER == "claude_code_cli":
        return _claude_code_cli_call(system, user)
    if _ant_client:
        r = _ant_client.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return (r.content[0].text or "").strip()

    # OpenAI-compat path (Gemini, local llama-server, OpenAI proper).
    # If this points at a local llama-server that's down, start it on demand so
    # the call uses real Qwen instead of erroring/degrading.
    _ensure_local_up()
    # 1 transient-error retry. Bad-request / 4xx do NOT retry — those are
    # caller bugs (malformed prompt, model name typo, oversize context).
    adjusted = _adjust_system(system)
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            r = _creative_oai.chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": adjusted},
                    {"role": "user", "content": user},
                ],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return _content_or_reasoning(r.choices[0].message)
        except Exception as exc:
            last_exc = exc
            name = type(exc).__name__
            # Only retry on transient connection-level errors.
            if name in ("APIConnectionError", "APITimeoutError", "ConnectionError",
                        "TimeoutError", "ReadTimeout", "ConnectError"):
                continue
            raise
    if last_exc:
        raise last_exc
    return ""


def _mechanical_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    strict = os.getenv("CONTENTOPS_STRICT_MECH_LLM", "0") == "1"
    last_exc: Exception | None = None
    if _mech_client:
        try:
            r = _mech_client.chat.completions.create(
                model=MECH_MODEL,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return (r.choices[0].message.content or "").strip()
        except Exception as exc:
            last_exc = exc
            if strict:
                raise
    # Fallback to creative tier
    if strict:
        raise RuntimeError(f"mechanical LLM unavailable: {last_exc}")
    return _creative_call(system, user, max_tokens, temperature)


def _strip_json_fences(raw: str) -> dict[str, Any]:
    """Parse JSON from a model response. Tolerant of:
      - ``` fences (with or without json language tag)
      - leading/trailing prose
      - trailing commas before } or ]
      - // line comments + /* block comments
      - single-quoted strings (fallback when double-quote parse fails)
    Small local models (Qwen3-8B etc) emit these regularly.
    """
    import re as _re

    cleaned = raw.strip()
    # Strip fenced blocks
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```", 2)[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.rsplit("```", 1)[0].strip()
    # Snip to the first { ... last }
    start = cleaned.find("{")
    end   = cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Repair pass: strip comments + trailing commas, retry
    repaired = _re.sub(r"//[^\n]*", "", cleaned)            # // line comments
    repaired = _re.sub(r"/\*.*?\*/", "", repaired, flags=_re.DOTALL)  # /* block */
    repaired = _re.sub(r",(\s*[}\]])", r"\1", repaired)     # trailing commas
    try:
        return json.loads(repaired)
    except json.JSONDecodeError:
        pass

    # Last-resort: try the `json-repair` library if installed
    try:
        from json_repair import repair_json
        fixed = repair_json(repaired)
        if fixed:
            return json.loads(fixed)
    except Exception:
        pass

    # Give up: re-raise the original error with the repaired blob attached
    raise json.JSONDecodeError(
        f"could not parse JSON after fence-strip + comment-strip + trailing-comma "
        f"fix. First 200 chars: {repaired[:200]!r}",
        repaired, 0,
    )


# ── Public API ────────────────────────────────────────────────────────────────

def chat(
    system: str,
    user: str,
    *,
    max_tokens: int = 400,
    temperature: float = 0.4,
) -> str:
    """Creative-tier chat completion (Sonnet/Opus). Used by scripts.py, hooks.py."""
    return _creative_call(system, user, max_tokens, temperature)


def chat_json(
    system: str,
    user: str,
    *,
    max_tokens: int = 400,
    temperature: float = 0.2,
) -> dict[str, Any]:
    """Creative-tier JSON completion. Used by scripts.py, hooks.py."""
    raw = _creative_call(
        system + "\n\nReturn ONLY a valid JSON object. No prose, no code fences.",
        user,
        max_tokens,
        temperature,
    )
    return _strip_json_fences(raw)


def chat_fast(
    system: str,
    user: str,
    *,
    max_tokens: int = 300,
    temperature: float = 0.2,
) -> str:
    """Mechanical-tier chat completion (Gemini/local). Used by signals.py, creator_harvest.py."""
    return _mechanical_call(system, user, max_tokens, temperature)


def chat_json_fast(
    system: str,
    user: str,
    *,
    max_tokens: int = 300,
    temperature: float = 0.2,
) -> dict[str, Any]:
    """Mechanical-tier JSON completion. Used by signals.py, influencers.py, creator_harvest.py."""
    raw = _mechanical_call(
        system + "\n\nReturn ONLY a valid JSON object. No prose, no code fences.",
        user,
        max_tokens,
        temperature,
    )
    return _strip_json_fences(raw)


def _opus_token_fresh() -> bool:
    """True if the Claude CLI's short-lived OAuth access token is still valid.

    The Max SUBSCRIPTION is valid, but the access token expires every few hours and
    the headless `claude -p` subprocess does NOT auto-refresh it (only interactive
    sessions do) -> 401. We pre-check expiry so the pipeline SKIPS Opus instantly
    when stale (no slow 401 wait) and goes straight to GPT-5.5. Fail-open (assume
    fresh) if creds can't be read, so a parsing quirk never blocks Opus entirely."""
    import json as _json, time as _t
    try:
        cred = Path.home() / ".claude" / ".credentials.json"
        if not cred.exists():
            return True
        d = _json.loads(cred.read_text(encoding="utf-8"))
        exp = (d.get("claudeAiOauth") or {}).get("expiresAt")
        if not exp:
            return True
        # expiresAt is epoch-ms; require ~2 min of headroom.
        return (exp / 1000.0) - _t.time() > 120
    except Exception:
        return True


def _opus_cli_call(system: str, user: str, *, effort: str = "medium",
                   timeout_s: int = 240) -> str:
    """One-shot Opus completion via the Claude Code CLI (operator's Max subscription).
    OPPORTUNISTIC ONLY (2026-06-04): GPT-5.5 is the reliable hero primary; Opus is
    used only when its token is fresh (pre-checked) — its access token expires every
    few hours and won't refresh in headless mode. Raises on any failure so the caller
    falls back to GPT-5.5."""
    if not Path(CLAUDE_BIN).exists():
        raise FileNotFoundError(f"Claude CLI not found at {CLAUDE_BIN}")
    if not _opus_token_fresh():
        raise RuntimeError("Opus CLI token expired (Max sub valid, but the short-lived "
                           "access token needs an interactive 'claude /login' refresh)")
    full_prompt = f"## SYSTEM\n{system}\n\n## TASK\n{user}"
    cmd = [CLAUDE_BIN, "--model", OPUS_MODEL,
           "--exclude-dynamic-system-prompt-sections", "--effort", effort, "-p"]
    # Strip the OAuth-style ANTHROPIC_API_KEY so the CLI uses ~/.claude creds.
    child_env = {k: v for k, v in os.environ.items()
                 if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    proc = subprocess.run(
        cmd, input=full_prompt, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout_s,
        env=child_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Opus CLI rc={proc.returncode}: "
                           f"{(proc.stderr or proc.stdout or '')[-300:]}")
    return (proc.stdout or "").strip()


def _gemini_pro_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    """Gemini 2.5 Pro via the OpenAI-compat Gemini endpoint (operator's owned
    subscription). Strong reasoning, fast, reliable — the default reasoning tier."""
    if not _mech_client:
        raise RuntimeError("no Gemini client configured")
    model = os.getenv("REASON_LLM_MODEL", "gemini-2.5-pro")
    r = _mech_client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return (r.choices[0].message.content or "").strip()


# ── LOCAL HERO floor: Qwen3-Coder-30B-A3B on :8091 ───────────────────────────
# The "be local" guarantee. When BOTH Opus and Gemini are down (e.g. token lapse
# + network/quota), hero work (DiagramSpec / flagship JSON) must NOT degrade to an
# empty dir — which is exactly what happened: the shared :8080 Qwen3-8B is too
# small to reliably emit a valid nested DiagramSpec, so spec-gen aborted and the
# education pipeline produced no video. The fix is a BIGGER local model as the hero
# floor: Qwen3-Coder-30B-A3B is an MoE (30B total / 3B active per token), so it runs
# from system RAM at usable speed even on an 8GB GPU. It lives on a SEPARATE port
# (:8091) and is CPU-only (-ngl 0) so it never contends for VRAM with the shared
# :8080 server (ragx CRAG critic, SisterProject council, CareerOps). Started on demand, once
# per process; if it can't come up we degrade to the 8B rather than hard-fail.
HERO_LOCAL_BASE  = os.getenv("HERO_LOCAL_BASE_URL", "http://127.0.0.1:8091/v1")
HERO_LOCAL_MODEL = os.getenv("HERO_LOCAL_MODEL", "qwen3-coder-30b-a3b")
HERO_LOCAL_BAT   = os.getenv("HERO_LOCAL_BAT",
                             r".\contentops\bin\llama-hero-30b.bat")
# The 30B floor runs CPU-only (-ngl 0) at ~8-15 tok/s, so a full DiagramSpec
# (prompt-eval of the research block + ~1500 output tokens) takes minutes, not the
# ~90 s tuned for fast cloud APIs. Give the floor its OWN generous timeout; the cloud
# tiers keep CLIENT_TIMEOUT_S so a hung Opus/Gemini/GPT call still fails fast and
# falls through instead of blocking the whole chain for 15 minutes.
HERO_LOCAL_TIMEOUT_S = float(os.getenv("HERO_LOCAL_TIMEOUT_S", "900"))
_hero_local_client = None
_hero_start_attempted = False


def _hero_local_is_up(timeout: float = 3.0) -> bool:
    import requests
    try:
        url = HERO_LOCAL_BASE.rstrip("/").rsplit("/v1", 1)[0] + "/health"
        return requests.get(url, timeout=timeout).status_code == 200
    except Exception:
        return False


def _ensure_hero_local_up(wait_s: int = 300) -> bool:
    """Start the 30B-A3B hero-floor server once, on demand. The 30B is ~18 GB and
    CPU-loads slowly, so the wait is generous. Returns True if up (already or after
    a successful start). Auto-start is opt-out: rename/remove the .bat to disable."""
    global _hero_start_attempted
    if _hero_local_is_up():
        return True
    if _hero_start_attempted or not os.path.exists(HERO_LOCAL_BAT):
        return _hero_local_is_up()
    _hero_start_attempted = True
    try:
        subprocess.Popen(
            ["cmd", "/c", HERO_LOCAL_BAT, "nopause"],
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False
    import time as _t
    deadline = _t.time() + wait_s
    while _t.time() < deadline:
        _t.sleep(5)
        if _hero_local_is_up():
            return True
    return False


def _hero_local_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    """Hero LOCAL floor: Qwen3-Coder-30B-A3B on :8091 (big enough to emit a valid
    DiagramSpec, unlike the shared 8B). Auto-starts the server once if down. Raises
    on any failure so the router degrades to the 8B draft floor."""
    global _hero_local_client
    if not _ensure_hero_local_up():
        raise RuntimeError("hero-local 30B server not up (and could not be started)")
    if _hero_local_client is None:
        from openai import OpenAI as _HOAI
        _hero_local_client = _HOAI(base_url=HERO_LOCAL_BASE, api_key="local",
                                   timeout=HERO_LOCAL_TIMEOUT_S, max_retries=0)
    # Qwen3 ships thinking-mode ON; /no_think keeps output in `content` (not
    # `reasoning_content`) so strict JSON doesn't get stranded in a reasoning block.
    sys_p = system if ("/no_think" in system or "/think" in system) else f"{system} /no_think"
    r = _hero_local_client.chat.completions.create(
        model=HERO_LOCAL_MODEL,
        messages=[{"role": "system", "content": sys_p},
                  {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return _content_or_reasoning(r.choices[0].message)


# ── GPT-5.5 (the "real work" reasoning workhorse) ────────────────────────────
# 2026-06-04: operator delegated model architecture with a cost rule — cheap/local
# for mechanical, a STRONG model (9/10+) for real creative reasoning. GPT-5.5 (via
# OPENAI_API_KEY) is verified-available and reliable, whereas Opus-CLI 401s on stale
# auth and Gemini 429s on quota. So GPT-5.5 is now the PRIMARY hero model; Opus/
# Gemini are opportunistic fallbacks, not the critical path (GPT-5.5's own advice).
_GPT55_MODEL = os.getenv("GPT55_MODEL", "gpt-5.5")
_openai_client = None
try:
    _oai_key = os.getenv("OPENAI_API_KEY", "")
    if _oai_key:
        from openai import OpenAI as _OpenAI
        _openai_client = _OpenAI(api_key=_oai_key, timeout=CLIENT_TIMEOUT_S,
                                 max_retries=0)
except Exception:
    _openai_client = None


def _gpt55_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    """GPT-5.5 via the OpenAI API (operator's subscription). Primary reasoning tier.

    GPT-5.5 is a REASONING model: it spends hidden reasoning tokens out of the
    completion budget BEFORE emitting visible output, so a budget sized for the
    answer alone returns an empty string (~476 reasoning tokens observed for a
    2-token answer). We add generous headroom so the visible JSON always fits.
    Also retries once without temperature (some reasoning models reject non-default
    temperature)."""
    if not _openai_client:
        raise RuntimeError("no OpenAI client (OPENAI_API_KEY missing)")
    budget = max(int(max_tokens) + 3000, 6000)   # reasoning headroom

    def _go(**extra) -> str:
        r = _openai_client.chat.completions.create(
            model=_GPT55_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            max_completion_tokens=budget,
            **extra,
        )
        return (r.choices[0].message.content or "").strip()

    try:
        out = _go(temperature=temperature)
    except Exception:
        out = _go()   # retry without temperature (reasoning models may reject it)
    if not out:
        raise RuntimeError("GPT-5.5 returned empty output (reasoning budget too low?)")
    return out


# ── Perplexity (research tier) ───────────────────────────────────────────────
# Perplexity Sonar Pro is a reasoner WITH live-web grounding + citations baked
# in. We treat it as the "research" tier of the router: use when the model
# needs facts that may have changed since training, NOT for creative work.
# Distinct from research.py's upstream call (which pulls a citation block we
# then pass to chat_json_reason). The research tier here is for when the LLM
# itself must fetch — e.g. "what shipped in the last 24h?" mid-conversation.
PPLX_KEY   = os.getenv("PERPLEXITY_API_KEY", "")
PPLX_MODEL = os.getenv("PPLX_MODEL", "sonar-pro")
PPLX_BASE  = os.getenv("PPLX_BASE_URL", "https://api.perplexity.ai")


def _perplexity_call(system: str, user: str, max_tokens: int, temperature: float) -> str:
    """Perplexity Sonar Pro via direct HTTP. Grounded responses with citations."""
    if not PPLX_KEY:
        raise RuntimeError("PERPLEXITY_API_KEY not set — research tier unavailable")
    import requests
    r = requests.post(
        f"{PPLX_BASE.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {PPLX_KEY}", "Content-Type": "application/json"},
        json={
            "model": PPLX_MODEL,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
        timeout=90,
    )
    r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip()


# ── The router itself ────────────────────────────────────────────────────────
# Tier decision matrix (locked 2026-05-30):
#
#   standard  -> Opus 4.8 -> Gemini 2.5 Pro -> [GPT-5.5] -> local 8B   — 90% of calls
#   hero      -> Opus 4.8 -> Gemini 2.5 Pro -> [GPT-5.5] -> local 30B  — specs/flagship
#   research  -> Perplexity Sonar Pro — when live-web grounding is required
#   bulk      -> chat_json_fast       — mechanical JSON, no reasoning depth needed
#
# Why this matrix:
#   - Gemini Pro is the workhorse: owned subscription, strong structured output,
#     2M-token context. The Max/Claude bucket is SHARED with SisterProject work — burning
#     Opus on every daily script starves higher-value calls.
#   - Opus 4.6 is reserved for accuracy-critical reasoning where a wrong answer
#     ships a bad video (a misdrawn RAG diagram = 0/10, exactly what happened).
#   - Perplexity is the "fetch fresh facts" tier — independent from research.py's
#     upstream pull; useful when the LLM itself must verify a claim mid-task.
#   - Council (Opus + Gemini, Opus judges) is opt-in via council_json_reason()
#     for the weekly flagship only; 3× cost, ~5% lift on daily, never autoroute.
def chat_json_reason(
    system: str,
    user: str,
    *,
    max_tokens: int = 1800,
    temperature: float = 0.5,
    tier: str = "standard",
) -> dict[str, Any]:
    """Reasoning-tier JSON router. Explicit `tier` beats env-var toggling — the
    caller declares intent ("this is a hero call", "this needs live facts") and
    the router picks the model. Always falls back so a render never hard-fails.

    Tier env override: REASON_TIER_OVERRIDE can force a tier globally (debug only)."""
    sj = system + "\n\nReturn ONLY a valid JSON object. No prose, no code fences."
    eff_tier = os.getenv("REASON_TIER_OVERRIDE") or tier
    # Legacy env flag keeps working: REASON_USE_OPUS=1 promotes standard -> hero.
    if eff_tier == "standard" and os.getenv("REASON_USE_OPUS", "0") == "1":
        eff_tier = "hero"

    # BULK — Gemini Flash via mechanical tier.
    if eff_tier == "bulk":
        return chat_json_fast(system, user, max_tokens=max_tokens, temperature=temperature)

    # RESEARCH — Perplexity Sonar Pro (grounded). Fall back to standard if no key.
    if eff_tier == "research":
        try:
            return _strip_json_fences(_perplexity_call(sj, user, max_tokens, temperature))
        except Exception as ex:
            print(f"[llm] research/Perplexity failed ({type(ex).__name__}: {str(ex)[:90]}); "
                  f"falling back to Gemini Pro")
            eff_tier = "standard"

    # HERO / STANDARD — "real work" chain. Locked ladder (2026-06-11): every tier
    # tried in order until one returns, so a render NEVER hard-fails.
    #   1. Opus 4.8 (Claude Max sub)  — $0 flat-rate, 9/10. Token freshness pre-checked
    #      so a stale token is skipped INSTANTLY (no slow 401); `claude /login` refreshes.
    #   2. Gemini 2.5 Pro (owned sub) — $0, near-Opus reasoning. THE free safety net.
    #      Previously skipped — that gap is what let a token lapse degrade hero work to
    #      draft quality (or, for diagrams, to NO spec at all -> the empty education dirs).
    #   3. GPT-5.5 API (metered)      — only if CONTENTOPS_ALLOW_PAID_FALLBACK=1 (OFF by
    #      default; we never charge without opt-in).
    #   4. LOCAL floor ("be local", $0, never offline-blocks):
    #        hero     -> Qwen3-Coder-30B-A3B on :8091 (MoE, big enough for a valid spec),
    #                    degrading to the 8B only if that server can't start.
    #        standard -> Qwen3-8B on :8080 (fast draft) + a LOUD re-login nudge.
    # CONTENTOPS_FORCE_NO_OPUS=1 skips tier 1 to exercise/verify the fallback chain.
    if eff_tier in ("hero", "standard"):
        # 1. Opus.
        if os.getenv("CONTENTOPS_FORCE_NO_OPUS", "0") != "1":
            try:
                return _strip_json_fences(_opus_cli_call(sj, user, effort="high"))
            except Exception as ex:
                print(f"[llm] Opus(sub) unavailable ({type(ex).__name__}: {str(ex)[:70]})")
        else:
            print("[llm] CONTENTOPS_FORCE_NO_OPUS=1 -> skipping Opus to test the fallback chain")
        # 2. Gemini 2.5 Pro — free, near-Opus. The re-plugged safety net.
        try:
            print("[llm] Opus down -> Gemini 2.5 Pro (owned sub, $0)")
            return _strip_json_fences(_gemini_pro_call(sj, user, max_tokens, temperature))
        except Exception as ex:
            print(f"[llm] Gemini Pro unavailable ({type(ex).__name__}: {str(ex)[:70]})")
        # 3. GPT-5.5 — metered, opt-in only.
        if os.getenv("CONTENTOPS_ALLOW_PAID_FALLBACK", "0") == "1":
            try:
                print("[llm] paid fallback enabled -> GPT-5.5 API (metered)")
                return _strip_json_fences(_gpt55_call(sj, user, max_tokens, temperature))
            except Exception as ex:
                print(f"[llm] GPT-5.5 unavailable ({type(ex).__name__}: {str(ex)[:70]}); trying local")
        # 4. Local floor. Hero gets the 30B (valid-spec capable); standard gets the 8B.
        if eff_tier == "hero":
            try:
                print("[llm] all cloud down -> LOCAL hero floor Qwen3-Coder-30B-A3B (:8091)")
                return _strip_json_fences(_hero_local_call(sj, user, max_tokens, temperature))
            except Exception as ex:
                print(f"[llm] 30B hero floor unavailable ({type(ex).__name__}: {str(ex)[:70]}); using 8B")
        print("[llm] *** Cloud tiers down — using FREE local Qwen (DRAFT quality). "
              "Run `claude /login` to restore $0 Opus 4.8 for 9/10 output. "
              "(Set CONTENTOPS_ALLOW_PAID_FALLBACK=1 to allow the metered GPT-5.5 API.) ***")
        return _strip_json_fences(_creative_call(sj, user, max_tokens, temperature))

    # Any other tier value -> Gemini then local (defensive default).
    try:
        return _strip_json_fences(_gemini_pro_call(sj, user, max_tokens, temperature))
    except Exception:
        return _strip_json_fences(_creative_call(sj, user, max_tokens, temperature))


def council_json_reason(
    system: str,
    user: str,
    *,
    max_tokens: int = 1800,
    temperature: float = 0.5,
) -> dict[str, Any]:
    """Council: run Opus + Gemini, Opus judges and returns the winner verbatim.

    Use SPARINGLY — ~3× the token cost of a single tier. Reserve for the weekly
    flagship video where quality > cost. NEVER call from daily cron.

    Failure modes:
      - one arm fails -> return the surviving arm directly
      - both fail    -> fall through to standard tier
      - judge fails  -> default to Opus's answer (it tends to be the stronger draft)
    """
    sj = system + "\n\nReturn ONLY a valid JSON object. No prose, no code fences."
    candidates: dict[str, dict] = {}
    try:
        candidates["opus"] = _strip_json_fences(_opus_cli_call(sj, user, effort="high"))
    except Exception as ex:
        print(f"[llm] council: Opus arm failed ({type(ex).__name__})")
    try:
        candidates["gemini"] = _strip_json_fences(_gemini_pro_call(sj, user, max_tokens, temperature))
    except Exception as ex:
        print(f"[llm] council: Gemini arm failed ({type(ex).__name__})")
    if not candidates:
        return chat_json_reason(system, user, max_tokens=max_tokens,
                                temperature=temperature, tier="standard")
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    judge_sys = ("You are a senior editor judging two JSON drafts for the same brief. "
                 "Pick the one with: sharper HOOK, more concrete FACTS/NUMBERS, more "
                 "specific CTA. Return ONLY the winning JSON verbatim. No prose, no fences.")
    judge_user = (f"BRIEF:\n{user[:1500]}\n\nCANDIDATE A:\n{json.dumps(candidates['opus'])}\n\n"
                  f"CANDIDATE B:\n{json.dumps(candidates['gemini'])}\n\nReturn the winning JSON.")
    try:
        return _strip_json_fences(_opus_cli_call(judge_sys, judge_user, effort="medium"))
    except Exception:
        return candidates.get("opus", candidates["gemini"])


def health() -> bool:
    """Return True if the creative-tier LLM endpoint is reachable.

    2026-05-11 fix: use a 2-second HTTP probe directly instead of going through
    the openai SDK's `.models.list()` call. The SDK call has no timeout override
    by default and was hanging the dashboard's `/api/health` endpoint for 60+
    seconds whenever the LLM server was busy. That hung the .bat launcher's
    30-second wait poll. Fast probe = fast failure path.
    """
    import requests
    try:
        base = (_creative_oai.base_url if _creative_oai else None) or os.environ.get(
            "LLM_BASE_URL", "http://localhost:8090/v1"
        )
        # OpenAI-compatible servers expose /v1/models; the base may end in /v1
        # already so strip a trailing slash before appending.
        url = str(base).rstrip("/") + "/models"
        r = requests.get(url, timeout=2)
        return r.status_code == 200
    except Exception:
        return False
