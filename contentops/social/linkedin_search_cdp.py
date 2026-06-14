"""LinkedIn profile search via raw CDP (bypass Playwright entirely).

Used because Playwright's connect_over_cdp hangs on the operator's Chrome
(verified 2026-05-15) — raw CDP responds in <1s.

Public:
    search_profiles(query, max_results=20) -> list[dict]   # READ-ONLY
"""
from __future__ import annotations

import json
import logging
import time
from urllib.parse import quote_plus

from . import cdp_lite
from .linkedin_outreach import (
    DAILY_CAPS,
    _bump_state,
    _check_captcha,
    _load_state,
    _trip_cooldown,
    CaptchaCooldown,
    DailyCapExceeded,
)

log = logging.getLogger("contentops.social.linkedin_search_cdp")

# JS scraper — resilient to LinkedIn CSS class changes.
# Strategy: use profile-link <a> as anchor. Walk up to find card container (li/article/div).
# Then extract name (visible text in link), headline + location from siblings.
# Last updated 2026-05-21 — LinkedIn dropped reusable-search__ classes.
SCRAPE_JS = r"""
(() => {
  const out = [];
  const seen = new Set();
  // Find every /in/ profile link in main content. Filter to ones inside the result list.
  const links = document.querySelectorAll('main a[href*="/in/"], section a[href*="/in/"]');
  links.forEach(a => {
    try {
      // The profile URL — strip query string + trailing slash
      const url = (a.href || '').split('?')[0].replace(/\/$/, '');
      if (!url || !url.includes('/in/')) return;
      if (seen.has(url)) return;

      // Walk up to find the result card container (li, article, or a div with multiple children)
      let card = a.parentElement;
      for (let hops = 0; hops < 10 && card; hops++) {
        if (card.tagName === 'LI' || card.tagName === 'ARTICLE') break;
        if (card.tagName === 'MAIN' || card.tagName === 'BODY') { card = null; break; }
        card = card.parentElement;
      }
      if (!card) return;

      // Within the card, look for visible text. LinkedIn puts the name in the link
      // (often inside an aria-hidden span to hide a sr-only "View profile" suffix).
      let name = '';
      const hiddenSpan = a.querySelector('span[aria-hidden="true"]');
      if (hiddenSpan) name = (hiddenSpan.textContent || '').trim();
      if (!name) name = (a.textContent || '').trim().replace(/View .*$/,'').trim();
      // De-dupe spaces + the dot-pattern LinkedIn adds (e.g. "John Doe • 2nd")
      name = name.replace(/\s+/g, ' ').replace(/\s*•\s*\d(?:st|nd|rd|th).*$/i, '').trim();
      if (!name || name.length < 2) return;

      // Headline + location: walk the card's descendant text nodes
      // Skip elements that ARE links (we want subtitle text, not other profile names)
      const subtitles = [];
      // Phrases that indicate LinkedIn Premium ads / unrelated UI bleeding in
      const adPhrases = [
        'reactivate premium', 'try premium', 'premium: 50% off',
        'cancel anytime', 'no hidden fees',
        'easily find people who are actively hiring',
        'search more efficiently with advanced search filters',
        'unlock the full list', 'see more profiles',
      ];
      card.querySelectorAll('div, p, span').forEach(el => {
        // Skip elements that contain a profile link (those are sibling results)
        if (el.querySelector && el.querySelector('a[href*="/in/"]')) return;
        // Skip if the element itself is inside another /in/ link
        if (el.closest && el.closest('a[href*="/in/"]') && el.closest('a[href*="/in/"]') !== a) return;
        const t = (el.textContent || '').trim();
        if (t.length < 8 || t.length >= 200 || t === name || subtitles.includes(t)) return;
        const tl = t.toLowerCase();
        if (adPhrases.some(p => tl.includes(p))) return;
        subtitles.push(t);
      });
      // First plausible non-name string = headline; one containing comma + location-y keywords = location
      let headline = '';
      let location = '';
      for (const s of subtitles) {
        if (!headline && !/^\d+(st|nd|rd|th)$/i.test(s) && !s.toLowerCase().includes('mutual connection')) {
          headline = s.replace(/\s+/g,' ');
          continue;
        }
        if (!location && /,/.test(s) && s.length < 80) {
          location = s.replace(/\s+/g,' ');
          break;
        }
      }
      // Degree: look for "• 2nd" / "• 3rd" pattern in raw card text
      const cardText = (card.textContent || '');
      const degMatch = cardText.match(/•\s*(1st|2nd|3rd\+?)/i);
      const degree = degMatch ? degMatch[1] : '';

      const m = headline.match(/\s+at\s+(.+)$/i);
      const company = m ? m[1].trim() : null;

      seen.add(url);
      out.push({ profile_url: url, name, headline, location, company, degree });
    } catch(e) { /* skip */ }
  });
  return out;
})()
"""


# Predicate for "the search page has loaded results"
LOADED_PREDICATE = (
    "(document.querySelectorAll('a[href*=\"/in/\"]').length > 0)"
    " || document.querySelectorAll('[data-test-search-no-results]').length > 0"
    " || /\\/uas\\/login/i.test(location.pathname)"
    " || document.body.textContent.includes('No results found')"
)

# Predicate for "we hit a captcha / login wall"
BLOCKED_PREDICATE = (
    "(/\\/uas\\/login/i.test(location.pathname))"
    " || (/\\/checkpoint/.test(location.pathname))"
    " || document.body.textContent.includes('security check')"
    " || document.body.textContent.includes('Verify you')"
)


def _check_blocked(tab_id: str) -> str | None:
    """Check current page for REAL login/captcha walls. Tighter than substring matching
    on body text — that produced false positives because LinkedIn pages legitimately
    mention 'captcha' / 'verify' in footers/policies."""
    detect_js = """
    (() => {
      const url = location.href || '';
      if (/\\/uas\\/login/i.test(url)) return "login_redirect";
      if (/\\/checkpoint/i.test(url)) return "checkpoint_redirect";
      // Real CAPTCHA = visible recaptcha iframe
      const cap = document.querySelector('iframe[src*="recaptcha"], iframe[src*="captcha"], iframe[title*="recaptcha" i]');
      if (cap) {
        const r = cap.getBoundingClientRect();
        if (r.width > 50 && r.height > 50) return "captcha_iframe";
      }
      // Block-page heading (only in H1/H2/[role=heading], not body footer text)
      const headings = document.querySelectorAll('h1, h2, [role="heading"]');
      for (const h of headings) {
        const t = (h.textContent || '').trim().toLowerCase();
        if (t.includes("verify you") || t.includes("security check") ||
            t.includes("quick security check") || t.includes("take a quick break")) {
          return "blocker_heading:" + t.slice(0, 60);
        }
      }
      return null;
    })()
    """
    try:
        return cdp_lite.eval_in_tab(tab_id, detect_js, timeout=4)
    except Exception:
        return None


def search_profiles(query: str, max_results: int = 20, *, keep_tab: bool = False, network: str | None = None) -> list[dict]:
    """Search LinkedIn for people matching the query. Returns up to max_results cards.

    READ-ONLY. Counts against profile_view daily cap. Trips cooldown on captcha.

    network: filter by connection degree — None | "F" (1st) | "S" (2nd) | "O" (3rd+/Out).
             For warm outreach use "S" — 2nd-degree connections share at least one mutual
             contact, accept rates are ~3x higher, and free-account caps don't apply.
    """
    state = _load_state()
    _check_captcha(state)
    remaining = DAILY_CAPS["profile_view"] - state.get("counts", {}).get("profile_view", 0)
    if remaining <= 0:
        raise DailyCapExceeded(f"profile_view cap hit ({DAILY_CAPS['profile_view']}/day)")
    cap = min(max_results, remaining)

    url = f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(query)}"
    if network:
        # LinkedIn expects URL-encoded JSON array, e.g. ["S"] -> %5B%22S%22%5D
        url += f'&network=%5B%22{network}%22%5D'
    tab = cdp_lite.new_tab(url)
    tab_id = tab["id"]
    log.info(f"search '{query}' tab={tab_id[:12]}")

    try:
        # Wait for either results, no-results, or login redirect
        ok = cdp_lite.wait_for(tab_id, LOADED_PREDICATE, timeout=25)
        if not ok:
            log.warning(f"search '{query}' didn't reach a known state in 25s")

        # Check blocker
        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"search blocked: {blocked}")
            raise CaptchaCooldown(f"Search blocked: {blocked}")

        # Scroll a bit to lazy-load more cards
        cdp_lite.eval_in_tab(tab_id, "window.scrollTo(0, 1500);")
        cdp_lite.sleep_human(1.5, 1.5)
        cdp_lite.eval_in_tab(tab_id, "window.scrollTo(0, 3000);")
        cdp_lite.sleep_human(1.0, 1.0)

        # Scrape
        cards = cdp_lite.eval_in_tab(tab_id, SCRAPE_JS, timeout=10) or []
        log.info(f"search '{query}' returned {len(cards)} candidates")

        # Trim to cap and bump profile_view for each card recorded
        cards = cards[:cap]
        for _ in cards:
            _bump_state(state, "profile_view")
        return cards

    finally:
        if not keep_tab:
            cdp_lite.close_tab(tab_id)
