"""Asset fetcher for the infographic-video pipeline.

Pipeline position: step [4] - after planner emits the plan JSON, this module
resolves every `asset` reference in the plan's beats to a local file path.

Asset taxonomy (from SKILL.md):
  article_screenshot   -> Playwright screenshot of the URL at 1080x1920
  hero_image           -> og:image meta scrape (faster than Playwright)
  entity_logo          -> Clearbit logo API, fallback Wikipedia infobox
  supporting_image_N   -> inline <img> extraction from article HTML
  pexels_clip          -> handed off to video_render._composite_pexels_broll
  mermaid_diagram      -> handed off to diagram_renderer.render_mermaid
  svg_infographic      -> handed off to diagram_renderer.render_svg
  cover_frame_render   -> rendered by Remotion (no asset needed)
  stat_card_render     -> rendered by Remotion (no asset needed)

Design principles:
  - Fail-soft: if any asset fetch fails, return None and the renderer
    falls back to a Remotion text card. NEVER raise from a fetcher.
  - Cache aggressively: same URL = same hash = cached file. Don't re-fetch
    on every render attempt.
  - Parallel where possible: fetch_assets() launches all HTTP work concurrently.
"""
from __future__ import annotations

import hashlib
import logging
import os
import random
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

log = logging.getLogger("contentops.asset_fetcher")

ROOT = Path(__file__).resolve().parents[1]
ASSET_CACHE = ROOT / "data" / "asset_cache"
ASSET_CACHE.mkdir(parents=True, exist_ok=True)


# ── Hash-based caching ───────────────────────────────────────────────────────

def _cache_path(key: str, ext: str = "png") -> Path:
    """Deterministic cache path for a given key (url, query, entity name)."""
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return ASSET_CACHE / f"{h}.{ext}"


# ── 1. Article screenshot (Playwright) ───────────────────────────────────────

def fetch_article_screenshot(url: str, out_path: Path | None = None) -> Path | None:
    """Take a 1080x1920 screenshot of the article URL.

    Strategy: launch Playwright in headless mode, navigate, wait for network idle,
    scroll to top, take screenshot of the visible viewport (not full-page - we
    want the hero/headline area only).

    Returns Path on success, None on failure. Caches by URL hash.
    """
    if out_path is None:
        out_path = _cache_path(f"screenshot::{url}", "png")
    if out_path.exists() and out_path.stat().st_size > 5000:
        log.debug(f"asset cache hit: {out_path.name} for {url[:60]}")
        return out_path

    try:
        # Lazy-import - Playwright is heavy and not every render needs it
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.warning("playwright not installed - install with: pip install playwright")
        return None

    try:
        with sync_playwright() as p:
            # Chromium is the best supported on Windows
            browser = p.chromium.launch(headless=True,
                                         args=["--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(
                viewport={"width": 1080, "height": 1920},
                device_scale_factor=1.0,
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/126.0.0.0 Safari/537.36"),
            )
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            # Wait a couple seconds for hero image / above-the-fold content
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                pass  # networkidle can hang on slow ad-heavy sites
            # Dismiss cookie banners crudely
            for selector in (
                "button:has-text('Accept all')",
                "button:has-text('Accept')",
                "button:has-text('I agree')",
                "[aria-label='Close']",
                "[id*='cookie'] button",
            ):
                try:
                    page.locator(selector).first.click(timeout=2000)
                    break
                except Exception:
                    continue
            # Declutter: hide sidebars / comments / related / ads so the shot shows
            # the article hero, not page chrome (operator: screenshot was cluttered).
            try:
                page.add_style_tag(content=(
                    "aside,[class*='sidebar'],[id*='sidebar'],[class*='comment'],"
                    "[id*='comment'],[class*='related'],[class*='recommend'],"
                    "[class*='advert'],[class*='promo'],[class*='newsletter'],"
                    "[role='complementary'],[role='navigation']{display:none !important;}"
                ))
            except Exception:
                pass
            # Keep the RELIABLE top-of-page viewport shot (element-clip/scroll tricks
            # blanked out on lazy-load pages). We declutter via CSS above, then crop
            # the top strip in post (below) — robust, never blanks.
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(300)
            page.screenshot(path=str(out_path), full_page=False, type="png")
            browser.close()

        # Post-crop the top ~14% (nav/promo banner band) + rescale back to 1080x1920.
        # Deterministic — the banner is always at the top, so this reliably trims the
        # "JOIN THE COMMUNITY"/ad-bar clutter without risking a blank capture.
        try:
            from PIL import Image
            im = Image.open(out_path).convert("RGB")
            w, h = im.size
            top = int(h * 0.14)
            if h - top > 200:
                im.crop((0, top, w, h)).resize((1080, 1920), Image.LANCZOS).save(out_path)
        except Exception:
            pass
        if out_path.exists() and out_path.stat().st_size > 5000:
            log.info(f"article screenshot OK: {out_path.name} ({out_path.stat().st_size:,} bytes)")
            return out_path
        return None
    except Exception as ex:
        log.warning(f"article screenshot failed for {url[:60]}: {type(ex).__name__}: {ex}")
        return None


# ── 2. og:image hero scrape (faster fallback) ────────────────────────────────

def fetch_hero_image(url: str, out_path: Path | None = None) -> Path | None:
    """Scrape <meta property='og:image'> and download it.

    ~100x faster than Playwright. Use as fallback when screenshot fails or
    when the article's hero image alone is sufficient.
    """
    if out_path is None:
        out_path = _cache_path(f"hero::{url}", "png")
    if out_path.exists() and out_path.stat().st_size > 5000:
        return out_path

    try:
        r = requests.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/126.0.0.0",
        })
        if r.status_code != 200:
            log.warning(f"hero scrape: HTTP {r.status_code} for {url[:60]}")
            return None
        html = r.text[:200_000]  # only need the <head>
    except Exception as ex:
        log.warning(f"hero scrape: fetch failed for {url[:60]}: {ex}")
        return None

    # Try og:image, twitter:image, then any large <img> in article hero
    image_url = None
    for pattern in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)',
    ):
        m = re.search(pattern, html, re.IGNORECASE)
        if m:
            image_url = m.group(1)
            break
    if not image_url:
        return None

    # Resolve relative URLs
    if image_url.startswith("//"):
        image_url = "https:" + image_url
    elif image_url.startswith("/"):
        parsed = urlparse(url)
        image_url = f"{parsed.scheme}://{parsed.netloc}{image_url}"

    try:
        ir = requests.get(image_url, timeout=15, stream=True, headers={
            "User-Agent": "Mozilla/5.0",
        })
        if ir.status_code != 200:
            return None
        with open(out_path, "wb") as f:
            for chunk in ir.iter_content(chunk_size=65536):
                f.write(chunk)
        if out_path.exists() and out_path.stat().st_size > 5000:
            log.info(f"hero image OK: {out_path.name} ({out_path.stat().st_size:,} bytes)")
            return out_path
        return None
    except Exception as ex:
        log.warning(f"hero scrape: image download failed: {ex}")
        return None


# ── 2b. YouTube / video thumbnail (skip screenshotting cluttered video pages) ─

def fetch_youtube_thumbnail(video_id: str, out_path: Path | None = None) -> Path | None:
    """Download the highest-res thumbnail for a YouTube video id. Video source
    pages screenshot as cluttered chrome; the thumbnail is a clean, on-topic image."""
    if not video_id:
        return None
    if out_path is None:
        out_path = _cache_path(f"ytthumb::{video_id}", "jpg")
    if Path(out_path).exists() and Path(out_path).stat().st_size > 5000:
        return Path(out_path)
    for quality in ("maxresdefault", "sddefault", "hqdefault"):
        try:
            r = requests.get(f"https://img.youtube.com/vi/{video_id}/{quality}.jpg", timeout=10,
                             headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and len(r.content) > 5000:
                Path(out_path).write_bytes(r.content)
                log.info(f"youtube thumbnail OK: {video_id} ({quality})")
                return Path(out_path)
        except Exception:
            continue
    return None


# ── 3. Entity logo (Clearbit + Wikipedia fallback) ───────────────────────────

# Map of entity name -> known domain (Clearbit takes a domain, not a brand name)
_ENTITY_DOMAINS = {
    "openai": "openai.com",
    "anthropic": "anthropic.com",
    "google": "google.com",
    "microsoft": "microsoft.com",
    "amazon": "amazon.com",
    "meta": "meta.com",
    "apple": "apple.com",
    "nvidia": "nvidia.com",
    "tesla": "tesla.com",
    "github": "github.com",
    "huggingface": "huggingface.co",
    "hugging face": "huggingface.co",
    "vercel": "vercel.com",
    "cloudflare": "cloudflare.com",
    "stripe": "stripe.com",
    "coinbase": "coinbase.com",
    "perplexity": "perplexity.ai",
    "mistral": "mistral.ai",
    "cohere": "cohere.com",
    "groq": "groq.com",
    "nous research": "nousresearch.com",
    "x": "x.com",
    "xai": "x.ai",
}


def fetch_entity_logo(entity: str, out_path: Path | None = None) -> Path | None:
    """Get the company/product logo as a PNG.

    Source 1 (preferred): Clearbit logo API - free, no auth required for basic.
       https://logo.clearbit.com/<domain>
    Source 2 (fallback): try Wikipedia OGD image (less reliable).
    """
    if not entity:
        return None
    key = entity.strip().lower()
    if out_path is None:
        out_path = _cache_path(f"logo::{key}", "png")
    if out_path.exists() and out_path.stat().st_size > 1000:
        return out_path

    # Resolve to domain
    domain = _ENTITY_DOMAINS.get(key)
    if not domain:
        # Heuristic: try "<entity>.com" if entity has no spaces and looks like a brand
        candidate = re.sub(r"[^a-z0-9]", "", key)
        if 2 < len(candidate) < 20:
            domain = f"{candidate}.com"

    if domain:
        try:
            url = f"https://logo.clearbit.com/{domain}?size=512&format=png"
            r = requests.get(url, timeout=10)
            if r.status_code == 200 and len(r.content) > 1000:
                out_path.write_bytes(r.content)
                log.info(f"entity logo OK (clearbit): {entity} -> {out_path.name}")
                return out_path
            else:
                log.debug(f"clearbit returned {r.status_code} for {domain}")
        except Exception as ex:
            log.debug(f"clearbit fetch failed for {domain}: {ex}")

    return None


# ── 4. Inline image extraction (supporting_image_N) ──────────────────────────

def fetch_inline_images(url: str, max_count: int = 5) -> list[Path]:
    """Scrape the largest inline images from an article page.

    Returns list of local paths, ordered by image size (largest first).
    Useful for supporting_image_1..N references in the plan.
    """
    cache_key = f"inline::{url}"
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return []
        html = r.text[:500_000]
    except Exception:
        return []

    # Find all <img src=...>
    img_urls: list[str] = []
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE):
        src = m.group(1)
        if src.startswith("data:"):  # base64 embedded - skip
            continue
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            parsed = urlparse(url)
            src = f"{parsed.scheme}://{parsed.netloc}{src}"
        if src.startswith("http") and src not in img_urls:
            # Filter obvious non-content images (logos, icons, ads)
            if any(skip in src.lower() for skip in
                   ("favicon", "logo", "icon", "avatar", "tracking", "pixel",
                    "ads", "advert", "sprite", "1x1", "blank.gif")):
                continue
            img_urls.append(src)
        if len(img_urls) >= 20:  # cap candidates
            break

    # Download and keep the N largest
    candidates: list[tuple[int, Path]] = []
    for i, src in enumerate(img_urls):
        try:
            local = _cache_path(f"{cache_key}::{i}::{src}", "img")
            if local.exists():
                size = local.stat().st_size
            else:
                ir = requests.get(src, timeout=10, stream=True,
                                  headers={"User-Agent": "Mozilla/5.0"})
                if ir.status_code != 200:
                    continue
                local.write_bytes(ir.content)
                size = local.stat().st_size
            if size > 10_000:  # >10kb = probably content image
                candidates.append((size, local))
        except Exception:
            continue
        if len(candidates) >= 10:
            break

    candidates.sort(reverse=True)  # largest first
    return [p for _, p in candidates[:max_count]]


# ── 4b. Pexels stock photos (clean, on-topic — beats the page-screenshot) ─────

def _sample(items: list, count: int) -> list:
    """Pick up to `count` items at RANDOM from the relevance-ranked result pool.

    Pexels already returns on-topic, ranked results; taking a random subset (instead
    of the fixed top-N) means repeated runs on the SAME query produce DIFFERENT but
    still on-topic media -- so the same prompt no longer yields the identical video.
    Fail-soft: returns all items when the pool is at/below count.
    """
    if not items:
        return []
    if len(items) <= count:
        return list(items)
    return random.sample(items, count)


def fetch_pexels_photos(query: str, out_dir: Path, count: int = 4,
                        orientation: str = "portrait") -> list[Path]:
    """Search Pexels for clean, on-topic vertical stock photos; download up to
    `count`. Far cleaner + more reliable than screenshotting a source page.
    Returns [] on any failure (fail-soft)."""
    key = os.environ.get("PEXELS_API_KEY", "")
    if not key or not (query or "").strip():
        return []
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        r = requests.get(
            "https://api.pexels.com/v1/search",
            headers={"Authorization": key},
            params={"query": query, "per_page": min(max(count * 6, 30), 80),
                    "orientation": orientation, "size": "large"},
            timeout=15,
        )
        if r.status_code != 200:
            log.warning(f"pexels photo search HTTP {r.status_code} for {query!r}")
            return []
        photos = r.json().get("photos", [])
    except Exception as ex:
        log.warning(f"pexels photo search failed for {query!r}: {ex}")
        return []

    out: list[Path] = []
    for i, ph in enumerate(_sample(photos, count)):
        src = ph.get("src") or {}
        img_url = (src.get("portrait") or src.get("large2x")
                   or src.get("large") or src.get("original"))
        if not img_url:
            continue
        dest = out_dir / f"stock_{i}.jpg"
        try:
            ir = requests.get(img_url, timeout=15)
            if ir.status_code == 200 and len(ir.content) > 8000:
                dest.write_bytes(ir.content)
                out.append(dest)
        except Exception:
            continue
    if out:
        log.info(f"pexels photos OK: {len(out)} for {query!r}")
    return out


# ── 4c. Pexels stock VIDEOS (real motion b-roll — beats Ken-Burns stills) ─────

def fetch_pexels_videos(query: str, out_dir: Path, count: int = 4,
                        orientation: str = "portrait") -> list[Path]:
    """Search Pexels for clean vertical stock VIDEO clips; download up to `count`
    as mp4. Real motion reads far better than a Ken-Burns zoom on a still.
    Returns [] on any failure (fail-soft)."""
    key = os.environ.get("PEXELS_API_KEY", "")
    if not key or not (query or "").strip():
        return []
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        r = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": key},
            params={"query": query, "per_page": min(max(count * 6, 30), 80),
                    "orientation": orientation, "size": "medium"},
            timeout=20,
        )
        if r.status_code != 200:
            log.warning(f"pexels video search HTTP {r.status_code} for {query!r}")
            return []
        videos = r.json().get("videos", [])
        random.shuffle(videos)  # variety: don't always pick the same top clips for a query
    except Exception as ex:
        log.warning(f"pexels video search failed for {query!r}: {ex}")
        return []

    out: list[Path] = []
    for i, v in enumerate(videos):
        if len(out) >= count:
            break
        files = [f for f in (v.get("video_files") or [])
                 if f.get("file_type") == "video/mp4"
                 and (f.get("height") or 0) >= (f.get("width") or 0)]   # vertical only
        if not files:
            continue
        # Largest vertical file at/under 1280px wide (keeps render fast).
        files.sort(key=lambda f: -(f.get("width") or 0))
        pick = next((f for f in files if (f.get("width") or 0) <= 1280), files[-1])
        link = pick.get("link")
        if not link:
            continue
        dest = out_dir / f"clip_{i}.mp4"
        try:
            ir = requests.get(link, timeout=60)
            if ir.status_code == 200 and len(ir.content) > 50_000:
                dest.write_bytes(ir.content)
                out.append(dest)
        except Exception:
            continue
    if out:
        log.info(f"pexels videos OK: {len(out)} for {query!r}")
    return out


# ── 5. Asset orchestrator ────────────────────────────────────────────────────

def fetch_assets(plan: dict, render_dir: Path) -> dict[str, Path | None]:
    """Resolve every asset reference in the plan to a local file path.

    Returns a dict mapping asset_name -> Path | None. Beats whose asset
    couldn't be fetched will have None - the slideshow renderer treats those
    as "use a Remotion-rendered text card instead".

    Args:
      plan: the JSON spec from infographic_planner.plan_video()
      render_dir: per-script render directory (assets cache lives globally,
                  but symlinks/copies are placed here for traceability)
    """
    needed: set[str] = set()
    for beat in plan.get("beats", []):
        asset = beat.get("asset")
        if asset:
            needed.add(asset)
    log.info(f"asset_fetcher: {len(needed)} unique assets needed: {sorted(needed)}")

    out: dict[str, Path | None] = {}
    url = (plan.get("source_url")
           or plan.get("url")
           or "")
    primary_entity = plan.get("primary_entity", "")
    secondary_entities = plan.get("secondary_entities", []) or []

    if "article_screenshot" in needed and url:
        out["article_screenshot"] = fetch_article_screenshot(url)

    if "hero_image" in needed and url:
        out["hero_image"] = fetch_hero_image(url)
        # If screenshot failed, use hero as backup
        if out.get("article_screenshot") is None and out.get("hero_image"):
            out["article_screenshot"] = out["hero_image"]

    if "entity_logo" in needed:
        out["entity_logo"] = fetch_entity_logo(primary_entity)
        # If primary fails, try secondaries
        if out.get("entity_logo") is None:
            for ent in secondary_entities:
                p = fetch_entity_logo(ent)
                if p:
                    out["entity_logo"] = p
                    break

    # supporting_image_N
    if any(a.startswith("supporting_image_") for a in needed) and url:
        inline_imgs = fetch_inline_images(url, max_count=5)
        for i, p in enumerate(inline_imgs, start=1):
            out[f"supporting_image_{i}"] = p

    # Diagram assets are delegated to diagram_renderer (separate module)
    if "mermaid_diagram" in needed or "svg_infographic" in needed:
        try:
            from .diagram_renderer import render_plan_diagrams
            diagram_assets = render_plan_diagrams(plan, render_dir)
            out.update(diagram_assets)
        except ImportError:
            log.warning("diagram_renderer not yet wired - diagram assets will be missing")

    log.info(f"asset_fetcher: resolved {sum(1 for v in out.values() if v)} / {len(needed)} assets")
    return out


if __name__ == "__main__":
    # Smoke test
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    test_url = "https://www.anthropic.com/news/claude-3-5-sonnet"
    print("Testing article screenshot...")
    p = fetch_article_screenshot(test_url)
    print(f"  result: {p}")
    print("Testing hero image...")
    p = fetch_hero_image(test_url)
    print(f"  result: {p}")
    print("Testing entity logo (Anthropic)...")
    p = fetch_entity_logo("Anthropic")
    print(f"  result: {p}")
