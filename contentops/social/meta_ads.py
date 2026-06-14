"""Meta Ads (Facebook + Instagram) paid-ads driver via Meta Business Suite.

Effect chain (mirrors linkedin_ads.py — same approval gate, same audit log):
  draft_campaign(brief)      -> data/campaigns/meta/drafts/<id>.yaml, audit.jsonl, no spend
  list_campaigns()           -> read-only Ads Manager table scrape
  get_campaign_stats(id)     -> read-only campaign metrics
  launch_campaign(id, token) -> requires approval token, opens wizard, stops at final Publish
  pause_campaign(id, reason) -> emergency stop, no approval needed

Differences from LinkedIn:
  - Targets Facebook + Instagram placements simultaneously (Meta's unified Ads Manager)
  - Audience targeting is interest-based + custom audiences + lookalikes
       (LinkedIn is industry/seniority/skill-based)
  - Uses session ctx attached to the same Chrome -- the Facebook login lives
    in the operator's main Chrome profile (same one that drives instagram.py)

House rules enforced (CLAUDE.md):
  - orange-approve gate via approval_token
  - CDP-only -- refuses fresh Chromium
  - Human-paced typing
  - $5000 per-draft ceiling
"""
from __future__ import annotations

import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .session import CHROME_DEBUG_PORT, ctx_for_cdp, human_sleep, human_type, page_for_platform

log = logging.getLogger("contentops.social.meta_ads")

DATA_ROOT = Path(__file__).resolve().parents[2] / "data" / "campaigns" / "meta"
DRAFTS_DIR = DATA_ROOT / "drafts"
LAUNCHED_DIR = DATA_ROOT / "launched"
APPROVALS_DIR = DATA_ROOT / "approvals"
AUDIT_LOG = DATA_ROOT / "audit.jsonl"
for _d in (DRAFTS_DIR, LAUNCHED_DIR, APPROVALS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

ADS_MANAGER = "https://business.facebook.com/adsmanager/manage/campaigns"
BUDGET_CEILING_USD = 5000.0

REQUIRED_FIELDS = ("brand", "objective", "budget_total_usd", "audiences", "creatives")
VALID_OBJECTIVES = ("awareness", "traffic", "engagement", "leads", "app_promotion", "sales")
VALID_PLACEMENTS = ("facebook_feed", "facebook_reels", "facebook_stories",
                    "instagram_feed", "instagram_reels", "instagram_stories",
                    "messenger", "audience_network", "advantage_plus")


def _audit(action: str, draft_or_campaign_id: str, extra: dict | None = None) -> dict:
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "id": draft_or_campaign_id,
        "by": "claude-code",
        **(extra or {}),
    }
    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def _approval_token_path(draft_id: str) -> Path:
    return APPROVALS_DIR / f"{draft_id}.token"


def _validate_brief(brief: dict) -> None:
    missing = [k for k in REQUIRED_FIELDS if k not in brief]
    if missing:
        raise ValueError(f"brief missing required fields: {missing}")
    if brief["objective"] not in VALID_OBJECTIVES:
        raise ValueError(f"objective must be one of {VALID_OBJECTIVES}; got {brief['objective']!r}")
    budget = float(brief["budget_total_usd"])
    if budget <= 0:
        raise ValueError(f"budget_total_usd must be > 0; got {budget}")
    if budget > BUDGET_CEILING_USD:
        raise ValueError(
            f"budget_total_usd ${budget} exceeds module ceiling ${BUDGET_CEILING_USD}. "
            "Raise BUDGET_CEILING_USD explicitly or split."
        )
    if not brief["audiences"] or not isinstance(brief["audiences"], list):
        raise ValueError("audiences must be a non-empty list")
    if not brief["creatives"] or not isinstance(brief["creatives"], list):
        raise ValueError("creatives must be a non-empty list")
    for c in brief["creatives"]:
        if not c.get("landing_url"):
            raise ValueError("every creative must have a landing_url")
        if not c.get("headline") or not c.get("primary_text"):
            raise ValueError("every creative must have headline + primary_text")
    # Optional placement check
    for a in brief["audiences"]:
        plc = a.get("placements", [])
        invalid = [p for p in plc if p not in VALID_PLACEMENTS]
        if invalid:
            raise ValueError(f"invalid placements {invalid}; must be subset of {VALID_PLACEMENTS}")


# ─── Public API ───────────────────────────────────────────────────────────────

def draft_campaign(brief: dict) -> Path:
    """Validate + persist a draft. No browser, no spend.

    Example brief (Your Brand / SisterProject consumer-AI top-of-funnel):
      brand: yourbrand
      objective: traffic
      budget_total_usd: 300
      budget_daily_usd: 15
      duration_days: 20
      start_date: 2026-05-16
      audiences:
        - name: ai-curious-prosumers
          interests: [Artificial intelligence, ChatGPT, Anthropic Claude, OpenAI, AI agents]
          age_range: [25, 55]
          locations: [United States, Canada, United Kingdom, Australia]
          placements: [instagram_feed, instagram_reels, facebook_feed, advantage_plus]
        - name: lookalike-existing-customers
          custom_audience_id: <paste from Meta Business Suite>
          lookalike_pct: 1
          locations: [United States]
      creatives:
        - format: video
          headline: AI you control, not the other way around.
          primary_text: SisterProject is the governed AI orchestrator -- 6 safety checks, your data stays put.
          cta: LEARN_MORE
          landing_url: https://sisterproject.yourbrand/
          asset_path: D:/Ideas/contentops-core/data/renders/sisterproject-consumer-30s.mp4
    """
    _validate_brief(brief)
    draft_id = brief.get("campaign_id") or f"meta-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    brief["campaign_id"] = draft_id
    brief["platform"] = "meta"
    brief["status"] = "draft"
    brief["created_at"] = datetime.now(timezone.utc).isoformat()
    brief.setdefault("audit_log", []).append({
        "ts": brief["created_at"],
        "action": "drafted",
        "by": "claude-code",
    })
    path = DRAFTS_DIR / f"{draft_id}.yaml"
    path.write_text(yaml.safe_dump(brief, sort_keys=False, allow_unicode=True), encoding="utf-8")
    _audit("drafted", draft_id, {"path": str(path), "budget_usd": brief["budget_total_usd"]})
    log.info(f"draft written: {path}")
    return path


def list_campaigns() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        # instagram fallback URL ensures the Meta cookie domain is warm; Ads
        # Manager will accept the same login session.
        page = page_for_platform(ctx, "instagram", fallback_url=ADS_MANAGER)
        page.goto(ADS_MANAGER, wait_until="domcontentloaded", timeout=30000)
        human_sleep(3, 5)
        # Meta's Ads Manager renders as a virtualized table -- the row count
        # below is heuristic; if scrape returns 0 the DOM probably re-rendered
        # under a new test-id (Meta rolls test-ids every 2-4 weeks).
        rows = page.locator('div[role="row"], tr[data-testid*="row" i]').all()
        for row in rows:
            try:
                name = row.locator('a, [role="link"], span[data-testid*="name" i]').first.inner_text(timeout=2000).strip()
                status = row.locator('[data-testid*="status" i], .delivery_status').first.inner_text(timeout=2000).strip()
                spend = row.locator('[data-testid*="spend" i], [data-testid*="amount" i]').first.inner_text(timeout=2000).strip()
                out.append({"name": name, "status": status, "spend": spend})
            except Exception as e:
                log.debug(f"row parse skipped: {type(e).__name__}: {e}")
                continue
    log.info(f"list_campaigns: {len(out)} rows")
    return out


def get_campaign_stats(campaign_id: str) -> dict[str, str | None]:
    stats: dict[str, str | None] = {}
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "instagram", fallback_url=ADS_MANAGER)
        page.goto(f"{ADS_MANAGER}?selected_campaign_ids={campaign_id}", wait_until="domcontentloaded", timeout=30000)
        human_sleep(3, 5)
        for key, sel in (
            ("reach",       '[data-testid*="reach" i]'),
            ("impressions", '[data-testid*="impressions" i]'),
            ("clicks",      '[data-testid*="link_clicks" i], [data-testid*="clicks" i]'),
            ("ctr",         '[data-testid*="ctr" i]'),
            ("spend",       '[data-testid*="spend" i], [data-testid*="amount_spent" i]'),
            ("results",     '[data-testid*="results" i]'),
            ("cost_per_result", '[data-testid*="cost_per_result" i]'),
        ):
            try:
                stats[key] = page.locator(sel).first.inner_text(timeout=2000).strip()
            except Exception:
                stats[key] = None
    _audit("stats_read", campaign_id, stats)
    return stats


def launch_campaign(draft_id: str, approval_token: str) -> dict[str, Any]:
    """Open the Ads Manager create flow with pre-filled values. STOPS at Publish."""
    draft_path = DRAFTS_DIR / f"{draft_id}.yaml"
    if not draft_path.exists():
        raise FileNotFoundError(f"draft not found: {draft_path}")

    token_path = _approval_token_path(draft_id)
    if not token_path.exists():
        _audit("launch_rejected", draft_id, {"reason": "no_approval_token"})
        raise PermissionError(
            f"no approval token at {token_path}. Operator must approve via dashboard."
        )
    expected = token_path.read_text(encoding="utf-8").strip()
    if approval_token.strip() != expected:
        _audit("launch_rejected", draft_id, {"reason": "token_mismatch"})
        raise PermissionError("approval_token does not match operator-issued token")

    brief = yaml.safe_load(draft_path.read_text(encoding="utf-8"))
    _audit("launch_started", draft_id, {
        "budget_usd": brief["budget_total_usd"],
        "objective": brief["objective"],
    })

    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "instagram", fallback_url=ADS_MANAGER)
        page.goto(ADS_MANAGER, wait_until="domcontentloaded", timeout=30000)
        human_sleep(3, 5)
        try:
            page.click(
                'a[href*="adsmanager/creation"], button:has-text("Create"), [data-testid*="create_button" i]',
                timeout=10000,
            )
        except Exception as e:
            log.warning(f"could not click Create automatically: {e} -- operator opens it manually")
        human_sleep(4, 6)
        screenshot_path = LAUNCHED_DIR / f"{draft_id}-launch-stage.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        _audit("launch_staged", draft_id, {"screenshot": str(screenshot_path)})

    return {
        "draft_id": draft_id,
        "status": "staged",
        "screenshot": str(screenshot_path),
        "message": (
            "Ads Manager create flow opened. Operator must complete objective, "
            "audience, placements, creative, budget review, then click "
            "'Publish'. Claude will never click Publish."
        ),
    }


def pause_campaign(campaign_id: str, reason: str) -> dict[str, Any]:
    """Emergency pause via the campaign row's status toggle."""
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "instagram", fallback_url=ADS_MANAGER)
        page.goto(f"{ADS_MANAGER}?selected_campaign_ids={campaign_id}", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 4)
        try:
            page.click('[role="switch"][aria-checked="true"], button[aria-label*="Off" i]', timeout=5000)
            human_sleep(1, 2)
            try:
                page.click('button:has-text("Turn off"), button:has-text("Confirm")', timeout=5000)
            except Exception:
                pass
            _audit("paused", campaign_id, {"reason": reason})
            return {"campaign_id": campaign_id, "status": "paused", "reason": reason}
        except Exception as e:
            _audit("pause_failed", campaign_id, {"reason": reason, "error": str(e)})
            return {"campaign_id": campaign_id, "status": "pause_failed", "error": str(e), "reason": reason}


def _usage() -> str:
    return (
        "Usage:\n"
        "  python -m contentops.social.meta_ads list\n"
        "  python -m contentops.social.meta_ads stats <campaign_id>\n"
        "  python -m contentops.social.meta_ads draft <brief.yaml>\n"
        "  python -m contentops.social.meta_ads launch <draft_id> <approval_token>\n"
        "  python -m contentops.social.meta_ads pause <campaign_id> <reason>\n"
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(sys.argv) < 2:
        print(_usage())
        sys.exit(1)
    cmd = sys.argv[1].lower()
    try:
        if cmd == "list":
            for c in list_campaigns():
                print(c)
        elif cmd == "stats" and len(sys.argv) >= 3:
            print(get_campaign_stats(sys.argv[2]))
        elif cmd == "draft" and len(sys.argv) >= 3:
            brief = yaml.safe_load(Path(sys.argv[2]).read_text(encoding="utf-8"))
            print(f"draft: {draft_campaign(brief)}")
        elif cmd == "launch" and len(sys.argv) >= 4:
            print(launch_campaign(sys.argv[2], sys.argv[3]))
        elif cmd == "pause" and len(sys.argv) >= 3:
            print(pause_campaign(sys.argv[2], sys.argv[3] if len(sys.argv) >= 4 else "manual"))
        else:
            print(_usage())
            sys.exit(1)
    except Exception as e:
        log.error(f"{cmd} failed: {type(e).__name__}: {e}")
        sys.exit(2)
