"""Load Claude SKILL.md files into native code paths so the production pipeline
benefits from operator-curated skills even when the Claude-Code subprocess
path is broken (OAuth expiry) or skipped.

Why this exists: ContentOps's `produce.py` originally invoked `claude -p @brief.md`
and let Claude Code load skills natively (contentops-director, video-skills-router,
voice-direction, scene-generation, edit-choreography, video-qa, etc.). When that
path falls back to the native deterministic renderer, those skills get bypassed
and the LLM has no skill-derived guidance — which produces "fine but not viral"
output.

This module reads SKILL.md files directly and returns their body content as a
string suitable for injection into any system prompt. Plain markdown — every
LLM tokenizer handles it.

Search order (first hit wins):
  1. `~/.claude/skills/<name>/SKILL.md`        (Claude Code's user-scoped skills)
  2. `skills\\<name>\\SKILL.md`    (curated Your Brand shared skills)
  3. `skills-external\\*/<name>/SKILL.md`  (cleared third-party imports)

Cache: in-memory, keyed by skill name. ContentOps is single-process, so we
don't need an LRU eviction — just keep loaded skills resident.

Usage:
    from contentops.skill_loader import load_skill, load_skills

    rules = load_skill("scriptwriting-shortform")
    rules += load_skill("video-hook")

    # Or in bulk for prompt building:
    skills_block = load_skills([
        "scriptwriting-shortform",
        "video-hook",
        "persona-content-creator",
        "news-to-video",
    ])
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterable

log = logging.getLogger("contentops.skill_loader")

_USER_SKILLS = Path.home() / ".claude" / "skills"
_AGENT_SKILLS = Path(r"skills")
_AGENT_EXTERNAL = Path(r"skills-external")

_CACHE: dict[str, str] = {}


def _strip_frontmatter(text: str) -> str:
    """Strip a leading YAML frontmatter block (`---\\n...\\n---\\n`) if present.

    Keeps the markdown body. The frontmatter is metadata for the Claude runtime
    — name, description, allowed-tools — not content the LLM should consume.
    """
    if not text.startswith("---"):
        return text
    # Find the closing fence
    nl = text.find("\n", 3)
    if nl < 0:
        return text
    end = text.find("\n---", nl)
    if end < 0:
        return text
    body_start = end + len("\n---")
    # Skip optional trailing newline after the closing ---
    while body_start < len(text) and text[body_start] in ("\n", "\r"):
        body_start += 1
    return text[body_start:]


def _resolve_skill_path(name: str) -> Path | None:
    """Walk the search order. Returns the SKILL.md path or None."""
    direct_paths = [
        _USER_SKILLS / name / "SKILL.md",
        _AGENT_SKILLS / name / "SKILL.md",
    ]
    for p in direct_paths:
        if p.exists():
            return p
    # Search third-party-cleared collections
    if _AGENT_EXTERNAL.exists():
        for sub in _AGENT_EXTERNAL.iterdir():
            if not sub.is_dir():
                continue
            candidate = sub / name / "SKILL.md"
            if candidate.exists():
                return candidate
    return None


def _truncate_at_paragraph(body: str, max_chars: int) -> str:
    """Trim body at last paragraph break before max_chars. Falls back to hard-cut
    if the closest paragraph break is too far back (>1500 chars before the cap)."""
    if len(body) <= max_chars:
        return body
    cut = body.rfind("\n\n", 0, max_chars)
    if cut < max_chars - 1500:  # closest break too far back — just hard-cut
        cut = max_chars
    return body[:cut].rstrip() + "\n\n[... skill truncated for prompt budget ...]"


def load_skill(name: str, *, max_chars: int = 8000) -> str:
    """Return the body content of `<name>/SKILL.md` (frontmatter stripped).

    Returns "" if the skill isn't found. The FULL body is cached for the
    process lifetime; truncation is applied at read time so different callers
    can ask for different budgets without poisoning each other's cache.

    `max_chars` truncates at the closest paragraph boundary before the cap.
    """
    body = _CACHE.get(name)
    if body is None:
        path = _resolve_skill_path(name)
        if not path:
            log.warning(f"skill not found: {name}")
            _CACHE[name] = ""
            return ""
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as ex:
            log.warning(f"could not read skill {name} at {path}: {ex}")
            _CACHE[name] = ""
            return ""
        body = _strip_frontmatter(raw)
        _CACHE[name] = body
        log.info(f"loaded skill: {name} ({len(body):,} chars from {path})")
    return _truncate_at_paragraph(body, max_chars)


def load_skills(names: Iterable[str], *, max_chars_per_skill: int = 6000,
                joiner: str = "\n\n---\n\n") -> str:
    """Bulk-load N skills + concatenate into a single prompt-injectable block.

    Each skill is wrapped with a `### Skill: <name>` header so the LLM can
    distinguish them. Missing skills are silently skipped (logged as warnings).
    """
    parts: list[str] = []
    for name in names:
        body = load_skill(name, max_chars=max_chars_per_skill)
        if body:
            parts.append(f"### Skill: {name}\n\n{body.strip()}")
    return joiner.join(parts)


def list_loaded() -> list[str]:
    """Return names of all skills that have been loaded this process (debug helper)."""
    return sorted(k for k, v in _CACHE.items() if v)


def clear_cache() -> None:
    """Drop the in-memory cache. Useful when iterating on a skill file."""
    _CACHE.clear()
