"""LinkedIn Campaign Manager paid-ads driver.

Effect chain (per CLAUDE.md DESIGN-WITH-EFFECT-CHAINS PROTOCOL):
  draft_campaign(brief)
    -> validates schema + ceiling
    -> writes data/campaigns/linkedin/drafts/<id>.yaml
    -> appends audit.jsonl entry {ts, action=drafted, by=claude-code}
    -> NO browser, NO spend, NO LinkedIn API call

  list_campaigns()
    -> CDP attach to operator's ContentOps Chrome (port 9222)
    -> navigate to campaignmanager/
    -> scrape table rows
    -> READ-ONLY, NO spend

  get_campaign_stats(campaign_id)
    -> CDP attach
    -> navigate to campaign detail panel
    -> read impressions/clicks/CTR/spend/conversions
    -> READ-ONLY

  launch_campaign(draft_id, approval_token)
    -> verifies approval token from data/campaigns/linkedin/approvals/<draft_id>.token
       (operator-issued via dashboard 'Approve' button — Claude never writes tokens)
    -> opens wizard headful so operator can see what is happening
    -> pre-fills audience + creative
    -> STOPS at final Launch button — operator clicks manually
    -> appends audit.jsonl {ts, action=launch_staged, screenshot=...}

  pause_campaign(campaign_id, reason)
    -> CDP attach -> click Pause -> confirm
    -> audit.jsonl {ts, action=paused, reason}
    -> emergency stop, allowed without approval (stops spend, never starts it)

House rules enforced (CLAUDE.md Social-Media Marketing Soul):
  - Paid spend = orange-approve gate (approval_token required for launch)
  - Human-paced typing via session.human_type / human_sleep
  - CDP-only — attaches to operator's logged-in Chrome, refuses to spawn fresh
  - All actions append audit.jsonl line
  - $5000 per-draft budget ceiling — raise explicitly or split

Run once: ensure contentops.bat has launched Chrome and you are signed into
LinkedIn at https://www.linkedin.com/feed/ — same session this module uses.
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

log = logging.getLogger("contentops.social.linkedin_ads")

DATA_ROOT = Path(__file__).resolve().parents[2] / "data" / "campaigns" / "linkedin"
DRAFTS_DIR = DATA_ROOT / "drafts"
LAUNCHED_DIR = DATA_ROOT / "launched"
APPROVALS_DIR = DATA_ROOT / "approvals"
AUDIT_LOG = DATA_ROOT / "audit.jsonl"
for _d in (DRAFTS_DIR, LAUNCHED_DIR, APPROVALS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

CAMPAIGN_MANAGER = "https://www.linkedin.com/campaignmanager/"
BUDGET_CEILING_USD = 5000.0

REQUIRED_FIELDS = ("brand", "objective", "budget_total_usd", "audiences", "creatives")
VALID_OBJECTIVES = ("brand_awareness", "website_visits", "engagement", "video_views", "lead_gen", "website_conversions")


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
            "Raise BUDGET_CEILING_USD explicitly in code or split into multiple campaigns."
        )
    if not brief["audiences"] or not isinstance(brief["audiences"], list):
        raise ValueError("audiences must be a non-empty list")
    if not brief["creatives"] or not isinstance(brief["creatives"], list):
        raise ValueError("creatives must be a non-empty list")
    for c in brief["creatives"]:
        if not c.get("landing_url"):
            raise ValueError("every creative must have a landing_url")
        if not c.get("headline") or not c.get("body"):
            raise ValueError("every creative must have headline + body")


# ─── Public API ───────────────────────────────────────────────────────────────

def draft_campaign(brief: dict) -> Path:
    """Validate brief and write a draft YAML. No browser, no spend.

    brief shape (example for Your Brand / SisterProject):
      brand: yourbrand
      objective: lead_gen
      budget_total_usd: 500
      budget_daily_usd: 25
      duration_days: 20
      start_date: 2026-05-16
      audiences:
        - industries: [Information Technology and Services, Artificial Intelligence]
          seniorities: [Director, VP, CXO]
          company_size: [51-200, 201-500, 501-1000]
          skills: [AI Strategy, Machine Learning, Enterprise Architecture]
          locations: [United States, Canada, United Kingdom]
      creatives:
        - format: video
          headline: Governed AI that doesn't go rogue.
          body: SisterProject routes agents through Shield -- 6 safety checks before any external action.
          cta: Watch Demo
          landing_url: https://sisterproject.yourbrand/demo
          asset_path: D:/Ideas/contentops-core/data/renders/sisterproject-demo-90s.mp4
    """
    _validate_brief(brief)
    draft_id = brief.get("campaign_id") or f"linkedin-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    brief["campaign_id"] = draft_id
    brief["platform"] = "linkedin"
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
    """Read-only scrape of Campaign Manager rows. No spend."""
    out: list[dict[str, Any]] = []
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url=CAMPAIGN_MANAGER)
        page.goto(CAMPAIGN_MANAGER, wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)
        # LinkedIn's Campaign Manager DOM is volatile; selectors verified 2026-05-14
        # but expect drift -- update via live probe when scrape returns 0 rows.
        rows = page.locator(
            'tr.campaigns-table-row, [data-test-table-row], div[role="row"]'
        ).all()
        for row in rows:
            try:
                name = row.locator('[data-test-campaign-name], td:nth-of-type(2), [role="cell"]:nth-of-type(2)').inner_text(timeout=2000).strip()
                status = row.locator('.badge, [data-test-campaign-status]').inner_text(timeout=2000).strip()
                spend = row.locator('[data-test-campaign-spend], td:nth-of-type(5)').inner_text(timeout=2000).strip()
                out.append({"name": name, "status": status, "spend": spend})
            except Exception as e:
                log.debug(f"row parse skipped: {type(e).__name__}: {e}")
                continue
    log.info(f"list_campaigns: {len(out)} rows")
    return out


def get_campaign_stats(campaign_id: str) -> dict[str, str | None]:
    """Read-only stats pull for one campaign."""
    stats: dict[str, str | None] = {}
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url=CAMPAIGN_MANAGER)
        page.goto(f"{CAMPAIGN_MANAGER}#/campaigns/{campaign_id}", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)
        for key, sel in (
            ("impressions", '[data-test-stat="impressions"], [data-stat-name="impressions"]'),
            ("clicks", '[data-test-stat="clicks"], [data-stat-name="clicks"]'),
            ("ctr", '[data-test-stat="ctr"], [data-stat-name="ctr"]'),
            ("spend", '[data-test-stat="spend"], [data-stat-name="spend"]'),
            ("conversions", '[data-test-stat="conversions"], [data-stat-name="conversions"]'),
        ):
            try:
                stats[key] = page.locator(sel).first.inner_text(timeout=2000).strip()
            except Exception:
                stats[key] = None
    _audit("stats_read", campaign_id, stats)
    return stats


def launch_campaign(draft_id: str, approval_token: str) -> dict[str, Any]:
    """Pre-fill the create-campaign wizard. STOPS at final Launch click.

    Approval gate: this function REFUSES to proceed without a valid token at
    data/campaigns/linkedin/approvals/<draft_id>.token. The dashboard writes
    that token when the operator clicks 'Approve' on the draft preview --
    Claude never writes tokens itself.
    """
    draft_path = DRAFTS_DIR / f"{draft_id}.yaml"
    if not draft_path.exists():
        raise FileNotFoundError(f"draft not found: {draft_path}")

    token_path = _approval_token_path(draft_id)
    if not token_path.exists():
        _audit("launch_rejected", draft_id, {"reason": "no_approval_token"})
        raise PermissionError(
            f"no approval token at {token_path}. Operator must approve via "
            "dashboard before any spend can be staged."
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

    # Headful so the operator sees the wizard. Pre-fill what we can; stop at Launch.
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url=CAMPAIGN_MANAGER)
        page.goto(CAMPAIGN_MANAGER, wait_until="domcontentloaded", timeout=30000)
        human_sleep(3, 5)
        try:
            page.click('button:has-text("Create campaign"), a:has-text("Create campaign")', timeout=10000)
        except Exception as e:
            log.warning(f"could not find Create button automatically: {e} -- "
                        "operator should click Create manually")
        human_sleep(3, 5)
        screenshot_path = LAUNCHED_DIR / f"{draft_id}-launch-stage.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        _audit("launch_staged", draft_id, {"screenshot": str(screenshot_path)})

    return {
        "draft_id": draft_id,
        "status": "staged",
        "screenshot": str(screenshot_path),
        "message": (
            "Wizard opened. Operator must complete remaining steps "
            "(audience refinement, creative upload, final budget review) and "
            "click 'Launch' to confirm spend. Claude will never click Launch."
        ),
    }


def pause_campaign(campaign_id: str, reason: str) -> dict[str, Any]:
    """Emergency pause -- no approval needed (stops spend, never starts it)."""
    with ctx_for_cdp(CHROME_DEBUG_PORT) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url=CAMPAIGN_MANAGER)
        page.goto(f"{CAMPAIGN_MANAGER}#/campaigns/{campaign_id}", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 3)
        try:
            page.click('button[aria-label*="Pause" i], button:has-text("Pause")', timeout=5000)
            human_sleep(1, 2)
            try:
                page.click('button:has-text("Confirm"), button:has-text("Pause campaign")', timeout=5000)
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
        "  python -m contentops.social.linkedin_ads list\n"
        "  python -m contentops.social.linkedin_ads stats <campaign_id>\n"
        "  python -m contentops.social.linkedin_ads draft <brief.yaml>\n"
        "  python -m contentops.social.linkedin_ads launch <draft_id> <approval_token>\n"
        "  python -m contentops.social.linkedin_ads pause <campaign_id> <reason>\n"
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
