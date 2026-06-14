"""ScrapeGraphAI scraper plugin (subprocess-isolated).

ContentOps's venv has spacy/thinc which conflict with scrapegraphai's
numpy>=2 requirement. To avoid breaking that dep tree, this plugin
SHELLS OUT to a worker script running in SisterProject's venv (where
scrapegraphai is already installed).

Flow:
    niches.yaml entry → ContentOps scheduler → this plugin's fetch()
        → subprocess: SisterProject's python.exe + worker.py
        → worker.py imports scrapegraphai + calls SmartScraperGraph
        → JSON stdout back to this plugin
        → ScrapedItem[] returned to scheduler

Use this scraper for niches that have NO RSS, NO API, and NO tweet
handle — pages where you just have a URL and need a list of new items
off it. Examples:
  - Anthropic / OpenAI / Google DeepMind announcement pages w/o RSS
  - Indie AI lab blogs on custom CMS
  - Conference / event schedule pages
  - Company press release pages

Niches.yaml shape:
    - name: anthropic_announcements
      type: scrapegraphai
      url: https://www.anthropic.com/news
      prompt: |
        Extract every news item: title, url, published date if visible,
        one-sentence summary. Return as a JSON list.
      limit: 20
      scrape_interval_minutes: 360       # 6h — slower than RSS by design

Trade-offs vs the existing RSS / HN / GitHub-trending scrapers:
  + Works on ANY page (no feed needed)
  + LLM understands semantic content even when markup changes
  - Slower (~30 s per scrape vs <1 s for RSS)
  - Needs llama-server up at 127.0.0.1:8080
  - Needs SisterProject's venv installed at the path below

If a niche HAS RSS, use the rss plugin — it's faster, cheaper, more
deterministic. This plugin is for the "no RSS, no API" gap.

Environment overrides:
    SCRAPEGRAPH_WORKER_PYTHON  — full path to a python.exe with
                                  scrapegraphai installed.
    SCRAPEGRAPH_WORKER_SCRIPT  — full path to worker.py.
    SCRAPEGRAPH_LLM_URL        — defaults to http://127.0.0.1:8080/v1.
    SCRAPEGRAPH_LLM_MODEL      — defaults to openai/qwen3-8b.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

from .base import BaseScraper, ScrapedItem, register_scraper

logger = logging.getLogger(__name__)


_DEFAULT_PROMPT = """\
Extract every distinct article / post / news item visible on this page.
For each item return: title, url (absolute), published_at (ISO-8601 or
the displayed date string), summary (one sentence), evidence_image_url
(best image for hero, or null).

Output ONLY a JSON list of objects. No markdown fences, no explanation.
/no_think
"""

# Default worker location — SisterProject's venv has scrapegraphai installed.
# Override via env vars if your layout differs.
_DEFAULT_WORKER_PYTHON = r".\SisterProject\venv_sisterproject\Scripts\python.exe"
_DEFAULT_WORKER_SCRIPT = r"mcp-servers\scrapegraph-local\worker.py"


def _resolve_worker() -> tuple[str, str]:
    py = os.environ.get("SCRAPEGRAPH_WORKER_PYTHON", _DEFAULT_WORKER_PYTHON)
    script = os.environ.get("SCRAPEGRAPH_WORKER_SCRIPT", _DEFAULT_WORKER_SCRIPT)
    return py, script


def _coerce_to_items_list(raw: Any) -> list[dict[str, Any]]:
    """LLM output normalization. Qwen sometimes returns:
        - a JSON list (preferred)
        - a JSON string that needs re-parsing
        - a dict with a single 'items' / 'articles' / 'results' key
    Coerce all of these into list[dict]."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for k in ("items", "articles", "results", "posts", "news", "data"):
            v = raw.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
        if any(k in raw for k in ("title", "url", "headline")):
            return [raw]
    return []


def _normalize_item(item: dict[str, Any], source_name: str,
                     source_url: str) -> ScrapedItem | None:
    title = (item.get("title") or item.get("headline") or "").strip()
    url = (item.get("url") or item.get("link") or "").strip()
    if not title or not url:
        return None
    if url.startswith("/") and source_url:
        url = urljoin(source_url, url)
    summary = (item.get("summary") or item.get("description")
               or item.get("excerpt") or "").strip()
    pub = item.get("published_at") or item.get("date") or item.get("published")
    if pub and not isinstance(pub, str):
        pub = str(pub)
    img = (item.get("evidence_image_url") or item.get("image")
           or item.get("thumbnail"))
    return ScrapedItem(
        source=f"scrapegraphai:{source_name}",
        title=title,
        url=url,
        summary=summary,
        published_at=pub,
        author=item.get("author"),
        evidence_image_url=img if isinstance(img, str) else None,
        extras={"raw": item},
    )


@register_scraper
class ScrapegraphScraper(BaseScraper):
    """LLM-powered universal scraper. Use when no RSS / API / feed exists.

    Subprocess-isolated: shells out to SisterProject's venv via worker.py so
    ContentOps's own deps (spacy, thinc, etc.) stay untouched.
    """

    TYPE = "scrapegraphai"
    REQUIRES_AUTH = False
    CONFIG_SCHEMA = {
        "name": {"type": "string", "required": True,
                  "hint": "Display name (e.g. 'anthropic_news')"},
        "url": {"type": "string", "required": True,
                 "hint": "The page to scrape"},
        "prompt": {"type": "string", "required": False,
                    "hint": "Custom extraction prompt; default extracts articles/posts"},
        "limit": {"type": "int", "default": 20,
                   "hint": "Max items to keep per scrape"},
        "headless": {"type": "bool", "default": True,
                      "hint": "Run Chromium headless (uncheck to debug visually)"},
        "timeout_s": {"type": "int", "default": 120,
                       "hint": "Hard timeout for the worker subprocess"},
    }

    def fetch(self, src_cfg: dict[str, Any],
              since: datetime | None = None) -> list[ScrapedItem]:
        name = src_cfg.get("name", "scrapegraphai")
        url = src_cfg.get("url", "").strip()
        if not url:
            self.log(f"missing url for {name}")
            return []
        prompt = (src_cfg.get("prompt") or _DEFAULT_PROMPT).strip()
        limit = int(src_cfg.get("limit", 20))
        headless = bool(src_cfg.get("headless", True))
        timeout_s = int(src_cfg.get("timeout_s", 120))

        worker_python, worker_script = _resolve_worker()
        if not (os.path.isfile(worker_python) and os.path.isfile(worker_script)):
            self.log(
                f"worker missing — set SCRAPEGRAPH_WORKER_PYTHON / "
                f"SCRAPEGRAPH_WORKER_SCRIPT, or fix the defaults "
                f"(py={worker_python}, script={worker_script})"
            )
            return []

        request = {
            "url": url,
            "prompt": prompt,
            "headless": headless,
            "model": os.environ.get("SCRAPEGRAPH_LLM_MODEL", "openai/qwen3-8b"),
            "base_url": os.environ.get("SCRAPEGRAPH_LLM_URL",
                                        "http://127.0.0.1:8080/v1"),
        }

        try:
            proc = subprocess.run(
                [worker_python, worker_script],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            self.log(f"worker timeout after {timeout_s}s for {url}")
            return []
        except Exception as e:
            self.log(f"worker spawn failed: {type(e).__name__}: {e}")
            return []

        if proc.returncode != 0:
            self.log(f"worker exit {proc.returncode}: {proc.stderr[:300]}")
            return []

        try:
            envelope = json.loads(proc.stdout)
        except Exception as e:
            self.log(f"worker stdout not JSON: {e} | stdout[:200]={proc.stdout[:200]}")
            return []

        if not envelope.get("ok"):
            self.log(f"worker error: {envelope.get('error')}")
            return []

        items_raw = _coerce_to_items_list(envelope.get("result"))
        if not items_raw:
            self.log(f"no items extracted from {url} (result type: {type(envelope.get('result')).__name__})")
            return []

        out: list[ScrapedItem] = []
        for item in items_raw[:limit]:
            normalized = _normalize_item(item, name, url)
            if not normalized:
                continue
            if since and normalized.published_at:
                pub_str = normalized.published_at[:19]
                if pub_str and pub_str < since.strftime("%Y-%m-%dT%H:%M:%S"):
                    continue
            out.append(normalized)

        self.log(f"scraped {len(out)} items from {name} ({url})")
        return out
