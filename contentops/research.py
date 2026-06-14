"""Perplexity Sonar Pro wrapper — fact-checked news research for script gen.

Per CLAUDE.md, ContentOps already has `PERPLEXITY_API_KEY` set in `.env` but no
code path used it. This module wraps Perplexity Sonar Pro and gets called by
`scripts.py:generate_script()` BEFORE the creative-tier LLM, so every script is
grounded in multi-source synthesis with citations instead of just the original
article title + summary.

Cost estimate: 5 sources × 3 articles × 4 runs/day × $0.005/call ≈ $0.30/day
→ $9/month → $5k credits last 46 years. Cost ceiling irrelevant.

Cache strategy: 6-hour TTL keyed by (topic, url) hash, written to
`data/research_cache/<sha1>.json`. Avoids re-researching the same article on
orchestrator retries.

Failure mode: if PERPLEXITY_API_KEY is missing or the API errors, returns an
empty-but-shaped dict so callers can `dict.get("summary", "")` without checks.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv(override=True)

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data" / "research_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

PERPLEXITY_API_KEY = os.getenv("PERPLEXITY_API_KEY", "")
PERPLEXITY_URL = os.getenv("PERPLEXITY_URL", "https://api.perplexity.ai/chat/completions")
PERPLEXITY_MODEL = os.getenv("PERPLEXITY_MODEL", "sonar-pro")
CACHE_TTL_SECONDS = 6 * 3600


def _cache_key(topic: str, url: str | None = None) -> str:
    raw = f"{topic}|{url or ''}".lower().strip()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: str) -> dict | None:
    f = CACHE_DIR / f"{key}.json"
    if not f.exists():
        return None
    if (time.time() - f.stat().st_mtime) > CACHE_TTL_SECONDS:
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None


def _cache_put(key: str, payload: dict) -> None:
    f = CACHE_DIR / f"{key}.json"
    f.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _empty_payload(reason: str = "") -> dict[str, Any]:
    return {
        "summary": "",
        "citations": [],
        "angles": [],
        "cached": False,
        "model": "none",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "error": reason or None,
    }


def research_topic(
    topic: str,
    *,
    niche: str | None = None,
    url: str | None = None,
    depth: int = 5,
    timeout: int = 30,
) -> dict[str, Any]:
    """Research a topic via Perplexity Sonar Pro. Returns a structured dict.

    Returns:
        {
          "summary":   str,            # 3-5 sentences synthesized from sources
          "citations": list[str],      # source URLs
          "angles":    list[str],      # 3-5 hook-worthy framings
          "cached":    bool,
          "model":     "sonar-pro",
          "ts":        ISO8601,
          "error":     None | str,     # populated on failure
        }
    """
    if not PERPLEXITY_API_KEY:
        return _empty_payload("PERPLEXITY_API_KEY missing")

    key = _cache_key(topic, url)
    cached = _cache_get(key)
    if cached:
        cached["cached"] = True
        return cached

    sys_prompt = (
        "You are a research analyst for a short-form video factory. "
        "When given a topic, return JSON with: "
        "(1) a 3-5 sentence factual summary synthesized from the most recent and "
        "authoritative sources you can find, "
        "(2) 3-5 contrarian or under-reported angles that would make strong viral "
        "hooks, framed as one short sentence each. "
        "Be concise. No fluff. Prefer primary sources over aggregators. "
        "Never invent statistics; if you cite a number, the source must back it."
    )
    user_parts = [f"Topic: {topic}"]
    if niche:
        user_parts.append(f"Niche context: {niche}")
    if url:
        user_parts.append(f"Original article URL: {url}")
    user_parts.append(
        f"Surface up to {depth} sources. "
        'Return ONLY JSON: {"summary":"...","angles":["...","...","..."]}'
    )
    user_prompt = "\n".join(user_parts)

    body = {
        "model": PERPLEXITY_MODEL,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 700,
        "return_citations": True,
    }
    headers = {
        "Authorization": f"Bearer {PERPLEXITY_API_KEY}",
        "Content-Type": "application/json",
    }

    try:
        r = requests.post(PERPLEXITY_URL, json=body, headers=headers, timeout=timeout)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        return _empty_payload(f"{type(exc).__name__}: {exc}")

    msg = data.get("choices", [{}])[0].get("message", {}) if data else {}
    content = (msg.get("content") or "").strip()
    # Perplexity returns citations either at top-level or per-message depending on
    # the API version. Try both.
    citations = data.get("citations") or msg.get("citations") or []

    summary = ""
    angles: list[str] = []
    try:
        cleaned = content
        if cleaned.startswith("```"):
            cleaned = cleaned.split("```", 2)[1]
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.rsplit("```", 1)[0].strip()
        s = cleaned.find("{")
        e = cleaned.rfind("}")
        if s >= 0 and e > s:
            parsed = json.loads(cleaned[s : e + 1])
            summary = (parsed.get("summary") or "").strip()
            angles = [a.strip() for a in (parsed.get("angles") or []) if a.strip()][:5]
    except Exception:
        pass
    if not summary:
        # Sonar sometimes returns prose instead of JSON. Take the first 1000 chars.
        summary = content[:1000]

    payload = {
        "summary": summary,
        "citations": [c for c in citations if isinstance(c, str)][:10],
        "angles": angles,
        "cached": False,
        "model": PERPLEXITY_MODEL,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "error": None,
    }
    _cache_put(key, payload)
    return payload


def format_for_prompt(research: dict) -> str:
    """Render a research dict as plain-text context to inject into a script prompt.

    Returns empty string if there's no useful research — caller can `+= ` safely.
    """
    if not research or not research.get("summary"):
        return ""
    parts = [
        "FACT-CHECKED RESEARCH (Perplexity Sonar Pro):",
        "",
        research["summary"],
    ]
    if research.get("angles"):
        parts.append("")
        parts.append("Hook-worthy angles to consider (use ONE — do not list all):")
        for i, a in enumerate(research["angles"], 1):
            parts.append(f"  {i}. {a}")
    if research.get("citations"):
        parts.append("")
        parts.append("Sources to credit if quoting:")
        for c in research["citations"][:5]:
            parts.append(f"  - {c}")
    return "\n".join(parts)


def health() -> bool:
    """Return True if Perplexity API responds to a tiny query."""
    if not PERPLEXITY_API_KEY:
        return False
    try:
        r = requests.post(
            PERPLEXITY_URL,
            json={
                "model": PERPLEXITY_MODEL,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 5,
            },
            headers={"Authorization": f"Bearer {PERPLEXITY_API_KEY}"},
            timeout=10,
        )
        return r.status_code == 200
    except Exception:
        return False
