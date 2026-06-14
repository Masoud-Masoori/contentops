"""Entity casting — extract named people / companies / products from a script and fetch
an authoritative image for each one. Lets the renderer CAST the right visual for a beat
when a specific entity is named (e.g. narration says "Anthropic's response" → Dario Amodei's
photo appears on screen, instead of generic Pexels stock).

Image sources (tier priority):
  1. Local curated cache (MODELS_ROOT/entities/<slug>.jpg) — pre-staged by operator
  2. Wikipedia REST API thumbnail — for real people (public figures, CEOs, journalists)
  3. Clearbit logo API — for companies with a known domain (free, no key required)
  4. Custom CDN lookup — for tech products (falls back to company logo)

Usage:
    from contentops.entity_cast import plan_entity_casting
    cast_map = plan_entity_casting(script, beats, render_dir)
    # Returns {"beat_id": Path_to_image, ...} — apply as beat_clips override
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Iterable

import requests

UA = {
    "User-Agent": "contentops/1.0 (+https://yourbrand; sisterproject@yourbrand)",
}

# Small curated corporate-domain map for the AI niche — expand as needed.
# Clearbit's logo API is free and doesn't need auth: https://logo.clearbit.com/<domain>
CORPORATE_DOMAINS = {
    # AI labs / products — most-mentioned in our 3 niches
    "anthropic": "anthropic.com",
    "claude": "anthropic.com",
    "claude code": "anthropic.com",
    "openai": "openai.com",
    "chatgpt": "openai.com",
    "gpt": "openai.com",
    "gpt-4": "openai.com",
    "gpt-5": "openai.com",
    "sora": "openai.com",
    "google": "google.com",
    "google deepmind": "deepmind.google",
    "deepmind": "deepmind.google",
    "gemini": "deepmind.google",
    "microsoft": "microsoft.com",
    "copilot": "github.com",
    "github copilot": "github.com",
    "nvidia": "nvidia.com",
    "meta": "meta.com",
    "llama": "meta.com",
    "cohere": "cohere.com",
    "mistral": "mistral.ai",
    "mistral ai": "mistral.ai",
    "perplexity": "perplexity.ai",
    "hugging face": "huggingface.co",
    "huggingface": "huggingface.co",
    "stability ai": "stability.ai",
    "midjourney": "midjourney.com",
    "runway": "runwayml.com",
    "runwayml": "runwayml.com",
    "elevenlabs": "elevenlabs.io",
    "xai": "x.ai",
    "grok": "x.ai",
    "groq": "groq.com",
    "cerebras": "cerebras.ai",
    # Dev / infrastructure
    "figma": "figma.com",
    "github": "github.com",
    "slack": "slack.com",
    "notion": "notion.so",
    "linear": "linear.app",
    "vercel": "vercel.com",
    "supabase": "supabase.com",
    "stripe": "stripe.com",
    "shopify": "shopify.com",
    "coinbase": "coinbase.com",
    "binance": "binance.com",
    # Common merchants the AI/ads niche mentions
    "grubhub": "grubhub.com",
    "doordash": "doordash.com",
    "uber": "uber.com",
    "uber eats": "ubereats.com",
    "getyourguide": "getyourguide.com",
    "get your guide": "getyourguide.com",
    "airbnb": "airbnb.com",
    "booking": "booking.com",
    "amazon": "amazon.com",
    "shopify": "shopify.com",
    "klarna": "klarna.com",
    "stripe": "stripe.com",
    # Cybersecurity niche
    "cisa": "cisa.gov",
    "krebs": "krebsonsecurity.com",
    "krebs on security": "krebsonsecurity.com",
    "bleeping computer": "bleepingcomputer.com",
    "the hacker news": "thehackernews.com",
    "connectwise": "connectwise.com",
    "fortinet": "fortinet.com",
    "palo alto networks": "paloaltonetworks.com",
    "crowdstrike": "crowdstrike.com",
    "sentinelone": "sentinelone.com",
}

# Known TECH PUBLIC FIGURES — keeps the heuristic from misclassifying them as
# companies, AND lets Wikipedia-thumbnail fetcher find them by canonical name.
KNOWN_PEOPLE = {
    "sam altman", "dario amodei", "demis hassabis", "sundar pichai",
    "satya nadella", "mark zuckerberg", "tim cook", "jensen huang",
    "elon musk", "mira murati", "ilya sutskever", "andrej karpathy",
    "yann lecun", "geoffrey hinton", "yoshua bengio", "fei-fei li",
    "andrew ng", "ed zitron", "casey newton", "kara swisher",
    "amol avasare",  # Anthropic head of growth — surfaced in script_39
    "brian krebs",
}

# Strong NON-ENTITY blocklist — things that look like proper nouns but aren't
# people or companies. Without this, "Great Wall" got classified as a person.
NON_ENTITIES = {
    "great wall", "wall street", "silicon valley", "wall street journal",
    "white house", "supreme court", "united states", "european union",
    "new york", "san francisco", "los angeles", "north america",
    "south america", "south korea", "north korea", "middle east",
    "south america", "world war", "civil war", "cold war",
    "ai dashboard", "ai company", "ai assistant", "ai coding",
    "data center", "data flow", "data dashboard", "data analytics",
    "social media", "tech company", "tech news", "tech industry",
    "open source", "machine learning", "deep learning", "language model",
}

# Known public-figure title hints — helps us say "Dario Amodei" is a person not a company.
# We still try Wikipedia even without this hint, but it's cheaper to filter first.
PERSON_TITLES = ["ceo", "founder", "cofounder", "co-founder", "president", "cto", "cfo",
                 "author", "journalist", "reporter", "podcaster", "researcher", "engineer",
                 "scientist", "professor", "analyst", "chief"]


def _slug(name: str) -> str:
    """Lowercase + spaces_to_underscore + strip punctuation."""
    return re.sub(r"[^a-z0-9_]", "", name.lower().replace(" ", "_").replace("-", "_"))


def _curated_cache_dir() -> Path:
    """Shared local cache so a photo of Dario fetched for one video is reused for the next."""
    root = Path(os.environ.get("MODELS_ROOT", "D:/Ideas/MODELS_ROOT")) / "entities"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _download(url: str, out: Path, timeout: int = 15) -> bool:
    """Best-effort image download. Returns True on success, False on any error."""
    try:
        r = requests.get(url, headers=UA, timeout=timeout, stream=True)
        if r.status_code != 200:
            return False
        with open(out, "wb") as f:
            for chunk in r.iter_content(chunk_size=64 * 1024):
                f.write(chunk)
        return out.exists() and out.stat().st_size > 2000
    except Exception:
        return False


def fetch_person_image(name: str, out_dir: Path) -> Path | None:
    """Try Wikipedia first (authoritative), then fall through.

    Wikipedia REST API returns the page summary with a `thumbnail.source` or
    `originalimage.source` URL. We prefer originalimage for better resolution
    when we'll ken-burns zoom on it.
    """
    slug = _slug(name)
    cache = _curated_cache_dir() / f"{slug}.jpg"
    # Tier 1: local cache hit
    if cache.exists() and cache.stat().st_size > 2000:
        local = out_dir / f"{slug}.jpg"
        if not local.exists():
            import shutil
            shutil.copy2(cache, local)
        return local
    # Tier 2: Wikipedia REST
    wiki_title = name.replace(" ", "_")
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{wiki_title}"
    try:
        r = requests.get(url, headers=UA, timeout=10)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    img_url = (data.get("originalimage") or {}).get("source") or \
              (data.get("thumbnail") or {}).get("source")
    if not img_url:
        return None
    out = out_dir / f"{slug}.jpg"
    if _download(img_url, out):
        # Also seed the cache so next render reuses
        if not cache.exists():
            import shutil
            try:
                shutil.copy2(out, cache)
            except OSError:
                pass
        return out
    return None


# Curated-asset map for products and concepts that neither Wikipedia nor Clearbit
# will serve well. Keys are lowercase canonical names; values are filenames inside
# MODELS_ROOT/entities/ that the operator has pre-staged (e.g. UI screenshots,
# pricing cards, cropped matrix tables). Extend freely as you render more stories.
PRODUCT_CURATED: dict[str, str] = {
    "claude code":        "claude_pro_card.png",        # pro tier card showing the $ price
    "claude pro":         "claude_pro_card.png",
    "claude cowork":      "claude_pricing_matrix.png",
    "pro plan":           "claude_pro_card.png",
    "pro tier":           "claude_pro_card.png",
    "pricing matrix":     "claude_pricing_matrix.png",
    "claude max":         "claude_pricing_matrix.png",
    "max plan":           "claude_pricing_matrix.png",
    "$20 plan":           "claude_pro_card.png",
    "twenty dollar plan": "claude_pro_card.png",
}


def fetch_product_image(name: str, out_dir: Path) -> Path | None:
    """For products (Claude Code, ChatGPT Plus, Copilot, etc) we prefer a curated
    screenshot over a generic company logo. The operator stages these in
    MODELS_ROOT/entities/ once; subsequent renders reuse them.

    Falls back to the parent company's logo via fetch_company_logo for unknown products.
    """
    key = name.lower().strip()
    curated_file = PRODUCT_CURATED.get(key)
    if curated_file:
        src = _curated_cache_dir() / curated_file
        if src.exists() and src.stat().st_size > 1000:
            slug = _slug(name)
            dst = out_dir / f"{slug}_product{src.suffix}"
            import shutil
            shutil.copy2(src, dst)
            return dst
    # Parent-company fallback: if product name starts with a known company, use its logo
    for company_key in CORPORATE_DOMAINS:
        if key.startswith(company_key + " ") or key == company_key:
            return fetch_company_logo(company_key, out_dir)
    return None


def fetch_company_logo(name: str, out_dir: Path) -> Path | None:
    """Clearbit logo API — free, no auth. Returns a square PNG ~128-256px.

    We also try the company's apex domain favicon as a fallback.
    """
    key = name.lower().strip()
    domain = CORPORATE_DOMAINS.get(key)
    if not domain:
        # Heuristic: try "<slug>.com" as a last resort
        slug = _slug(name)
        domain = f"{slug}.com"
    slug = _slug(name)
    cache = _curated_cache_dir() / f"{slug}_logo.png"
    if cache.exists() and cache.stat().st_size > 1000:
        local = out_dir / f"{slug}_logo.png"
        if not local.exists():
            import shutil
            shutil.copy2(cache, local)
        return local
    out = out_dir / f"{slug}_logo.png"
    import shutil

    def _save_to_cache():
        try:
            shutil.copy2(out, cache)
        except OSError:
            pass

    # Tier 1: Clearbit (transparent PNG, ~128-512px, no auth)
    if _download(f"https://logo.clearbit.com/{domain}?size=512", out):
        _save_to_cache()
        return out

    # Tier 2: Wikipedia REST API thumbnail of the company page (high-quality logos
    # for big tech). Operator feedback 2026-04-29: Anthropic + Grubhub returned
    # null on Clearbit. Wikipedia has both pages with logo images.
    try:
        wiki_title = name.replace(" ", "_")
        url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{wiki_title}"
        r = requests.get(url, headers=UA, timeout=15)
        if r.status_code == 200:
            data = r.json()
            thumb = (data.get("thumbnail") or {}).get("source")
            if thumb and _download(thumb, out):
                _save_to_cache()
                return out
    except Exception:
        pass

    # Tier 3: Google's favicon service (low-res 256px but always works)
    if _download(f"https://www.google.com/s2/favicons?domain={domain}&sz=256", out):
        _save_to_cache()
        return out

    # Tier 4: DuckDuckGo's icon service (sometimes works when Google's blocks)
    if _download(f"https://icons.duckduckgo.com/ip3/{domain}.ico", out):
        _save_to_cache()
        return out

    return None


def extract_entities_from_script(script: dict,
                                 research: dict | None = None) -> list[dict]:
    """Extract named entities using the local LLM (mechanical task — no creativity needed).
    Returns a list of {"name": str, "kind": "person"|"company"|"product", "confidence": 0-1,
    "aliases": [str]}.

    Falls back to regex-based extraction if LLM is unavailable.
    """
    text = " ".join([
        script.get("item_title") or "",
        script.get("hook") or "",
        script.get("body") or "",
        script.get("cta") or "",
    ])
    # Regex fallback: capitalized bigrams/trigrams, MINUS a stopword list of common
    # sentence-start words that get capitalized but aren't entities. Also filter
    # unit bigrams (1-word proper nouns are kept only if they're in a known list).
    import re as _re
    STOP_FIRST_WORDS = {
        "the", "a", "an", "on", "in", "at", "for", "by", "with", "to",
        "only", "gone", "here", "there", "now", "then", "our", "their",
        "his", "her", "they", "its", "this", "that", "these", "those",
        "what", "when", "where", "why", "how", "let", "still", "also",
        "translation", "receipt", "response", "excuse",
        "april", "may", "june", "july", "august", "september", "october",
        "november", "december", "january", "february", "march",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    }
    # Regex: capitalized word(s) up to trigram. Allows mixed-case after first cap
    # so "ChatGPT", "OpenAI", "GitHub", "iPhone", "DeepMind" are all caught.
    # Also explicitly captures GPT-4, GPT-5, Llama-3, Wan-2.2 etc. via the second pass.
    fallback = _re.findall(r"\b([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,2})\b", text)
    # Second pass: catch product names with hyphens/digits ("GPT-4", "Llama-3", "Claude-3")
    # The basic regex above stops at non-word chars which excludes hyphens.
    fallback += _re.findall(r"\b([A-Z][a-zA-Z]*(?:[-]?\d+(?:\.\d+)?)+)\b", text)
    # Dedupe and filter
    seen = set(); clean = []
    for n in fallback:
        k = n.lower()
        if k in seen: continue
        seen.add(k)
        # Drop if the FIRST word is a stopword (catches "On April", "Only paying", "Gone")
        first_word = k.split()[0]
        if first_word in STOP_FIRST_WORDS: continue
        # Drop known NON-entities (places, generic noun phrases). Without this,
        # "Great Wall" was classified as a person — Wikipedia photo fetched, no
        # relevance to a ChatGPT-ads video. (Operator feedback 2026-04-29.)
        if k in NON_ENTITIES: continue
        # Drop single-word entities that aren't in a known-entity table — too risky
        if " " not in n and n.lower() not in CORPORATE_DOMAINS and n.lower() not in {"dario", "claude", "openai", "anthropic", "chatgpt", "gemini", "grubhub"}:
            continue
        clean.append(n)
    # Ask LLM for a cleaner classification if reachable.
    # FIX 2026-04-29: was defaulting to :8080 but llama-server runs on :8090
    # per .env LLM_BASE_URL. Reading LLM_BASE_URL first so we hit the actual
    # running server. Without this, EVERY call here fell through to the dumb
    # heuristic that mis-classified "Great Wall" as a person.
    try:
        base_url = (os.environ.get("LLM_BASE_URL")
                    or os.environ.get("OPENAI_BASE_URL")
                    or "http://localhost:8090/v1")
        model = (os.environ.get("LLM_MODEL")
                 or os.environ.get("OPENAI_MODEL")
                 or "Qwen3-8B-Q4_K_M.gguf")
        system = (
            "You extract named entities for a short-form video. For each entity, output "
            "its canonical name and its kind (person|company|product). Only include "
            "entities that a viewer would recognize a photo/logo of — drop generic nouns."
        )
        # `/no_think` hint disables Qwen3's internal reasoning so the entire output
        # budget goes to the JSON answer (not consumed by hidden chain-of-thought).
        # Other models ignore this suffix harmlessly.
        user = (
            f"/no_think\nScript:\n{text}\n\n"
            "Return a JSON array like: "
            '[{"name": "Dario Amodei", "kind": "person", "aliases": ["Dario"]}, '
            '{"name": "Anthropic", "kind": "company", "aliases": []}]. '
            "Max 8 entities. Exclude generic nouns (Gone, Only, April, Receipt). "
            "Only include real proper nouns a viewer would recognize by face or logo. "
            "No preamble, no markdown."
        )
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": 0.0,
            "max_tokens": 400,
        }
        r = requests.post(f"{base_url}/chat/completions", json=payload, timeout=60)
        r.raise_for_status()
        raw = (r.json()["choices"][0]["message"]["content"] or "").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        s, e = raw.find("["), raw.rfind("]")
        if s != -1 and e != -1 and e > s:
            arr = json.loads(raw[s:e + 1])
            norm = []
            for item in arr:
                if not isinstance(item, dict): continue
                n = (item.get("name") or "").strip()
                k = (item.get("kind") or "").strip().lower()
                if not n or k not in {"person", "company", "product"}: continue
                norm.append({"name": n, "kind": k,
                             "aliases": [str(a) for a in (item.get("aliases") or [])]})
            if norm:
                return norm[:8]
    except Exception:
        pass
    # LLM unreachable → smart heuristic with explicit allow-lists.
    # Decision order (first match wins — defensive against the "Great Wall" failure):
    #   1. KNOWN_PEOPLE: explicit allowlist of public figures → person
    #   2. CORPORATE_DOMAINS: explicit allowlist of companies → company
    #   3. PERSON_TITLE in surrounding context (e.g. "CEO Dario") → person
    #   4. Otherwise: SKIP (don't guess) — better to miss an entity than to
    #      fetch a wrong photo. Operator feedback 2026-04-29: "Great Wall"
    #      was guessed as person via the multi-word default rule.
    out = []
    lower = text.lower()
    for n in clean[:8]:
        nl = n.lower()
        if nl in KNOWN_PEOPLE:
            out.append({"name": n, "kind": "person", "aliases": []})
        elif nl in CORPORATE_DOMAINS:
            out.append({"name": n, "kind": "company", "aliases": []})
        elif any(f"{t} {nl}" in lower or f"{nl} {t}" in lower for t in PERSON_TITLES):
            out.append({"name": n, "kind": "person", "aliases": []})
        # else: skip — guessing kind on unknown entities produces wrong-photo
        # disasters (Great Wall → person → Wikipedia thumb of Great Wall of China).
    return out


def cast_entities_to_beats(beats: list[dict], entities: list[dict],
                           entity_images: dict[str, Path]) -> dict[str, Path]:
    """For each beat, if its text mentions an entity we have an image for, return a mapping
    beat_id -> image path. Caller uses this as a beat_clips override.

    Matching uses WORD BOUNDARIES (\\b) not substring so "Ed" doesn't match inside
    "screenshotted". Aliases under 3 chars are dropped entirely (too high false-positive).
    Prefers the FIRST entity match in a beat (FIFO).

    Whitespace-collapse matching (2026-04-29 fix): script LLM may emit
    "GetYourGuide" with spaces like "Get Your Guide" or "get your guide".
    We canonicalize both sides by stripping whitespace before regex match,
    so any of these variants map to the same entity image. Without this,
    beat_03 saying "Grubhub, get your guide" missed GetYourGuide entity.
    """
    import re as _re
    mapping: dict[str, Path] = {}

    def _normalize(s: str) -> str:
        # Strip whitespace + lowercase. "Get Your Guide" -> "getyourguide".
        return _re.sub(r"\s+", "", s.lower())

    for b in beats:
        raw_text = (b.get("text") or "").lower()
        # Build a "compact" text for whitespace-stripped matching against
        # multi-word brand names that script may have spelled out.
        compact_text = _normalize(raw_text)
        for ent in entities:
            img = entity_images.get(ent["name"])
            if not img or not img.exists():
                continue
            terms = [ent["name"].lower()]
            terms += [a.lower() for a in (ent.get("aliases") or []) if len(a) >= 3]
            matched = False
            for term in terms:
                # Word-boundary regex match against raw text first
                pattern = r"\b" + _re.escape(term) + r"\b"
                if _re.search(pattern, raw_text):
                    matched = True
                    break
                # Whitespace-collapse fallback for multi-word brands written
                # as separate words in the script ("get your guide" matches
                # "getyourguide" entity name).
                compact_term = _normalize(term)
                if len(compact_term) >= 6 and compact_term in compact_text:
                    matched = True
                    break
            if matched:
                mapping[b["id"]] = img
                break
    return mapping


def plan_entity_casting(script: dict, beats: list[dict], render_dir: Path,
                        research: dict | None = None) -> tuple[list[dict], dict[str, Path]]:
    """High-level: extract entities from the script, fetch images, match to beats.

    Returns (entities, beat_to_image_map). Saves images under render_dir/entities/.
    """
    out_dir = render_dir / "entities"
    out_dir.mkdir(parents=True, exist_ok=True)

    entities = extract_entities_from_script(script, research)
    images: dict[str, Path] = {}
    for ent in entities:
        name, kind = ent["name"], ent["kind"]
        img_path: Path | None = None
        if kind == "person":
            img_path = fetch_person_image(name, out_dir)
        elif kind == "product":
            # Products: curated screenshots first (e.g. Claude Code → Pro pricing card),
            # then parent-company logo fallback. This is the fix for the "Pexels returns
            # car dashboard when narration says Claude Code's dashboard" problem.
            img_path = fetch_product_image(name, out_dir)
        elif kind == "company":
            img_path = fetch_company_logo(name, out_dir)
        if img_path and img_path.exists():
            images[name] = img_path
            ent["image_path"] = str(img_path)
        else:
            ent["image_path"] = None
    # Write manifest for debugging
    manifest = out_dir / "manifest.json"
    manifest.write_text(json.dumps(entities, indent=2, ensure_ascii=False), encoding="utf-8")

    beat_map = cast_entities_to_beats(beats, entities, images)
    return entities, beat_map


if __name__ == "__main__":
    # Quick smoke test
    import sys
    script = {
        "item_title": "Anthropic removes Claude Code from Pro",
        "hook": "Anthropic tried to quietly delete Claude Code from the $20 plan.",
        "body": "Ed Zitron screenshotted the Pro tier. Dario Amodei's team said it was a 2% test.",
        "cta": "What do you think?",
    }
    beats = [
        {"id": "beat_01", "text": "Anthropic tried to quietly delete Claude Code"},
        {"id": "beat_02", "text": "Ed Zitron screenshotted the Pro tier"},
        {"id": "beat_03", "text": "Dario Amodei's team said it was a 2% test"},
    ]
    tmp = Path("./_entity_smoke")
    tmp.mkdir(exist_ok=True)
    ents, mapping = plan_entity_casting(script, beats, tmp)
    print(json.dumps(ents, indent=2))
    print("Beat map:", {k: str(v) for k, v in mapping.items()})
