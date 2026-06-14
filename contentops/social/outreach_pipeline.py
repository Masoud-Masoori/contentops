"""LinkedIn outreach pipeline orchestrator.

CLI entrypoints (the only public API):
    python -m contentops.social.outreach_pipeline ingest <csv>
        Read prospects from CSV, init state files, queue connect-note drafts.

    python -m contentops.social.outreach_pipeline check-inbox
        Pull recent DMs from LinkedIn, match to prospects, classify replies,
        draft next-message responses, drop into drafts/ for approval.

    python -m contentops.social.outreach_pipeline check-accepts
        Pull pending invitations. Anything in CONNECT_SENT state that's NO LONGER
        pending = accepted. Transition state and queue Msg1 draft.

    python -m contentops.social.outreach_pipeline status
        Print summary: prospects by state, pending approvals, today's caps.

    python -m contentops.social.outreach_pipeline daily-report
        Write yesterday's report to reports/<date>.md.

This orchestrator does NOT send anything. All sends require operator approval
via the dashboard, which calls linkedin_outreach.connect_with_note() or
linkedin_outreach.send_dm() directly with a signed token.

Cron-friendly: register in task-control\\registry.yaml under group
'outreach' with schedule like 'every 30 minutes during 9am-5pm Tue-Thu'.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.social.outreach_pipeline")

from . import outreach_state as st
from . import reply_drafter as drafter
from .linkedin_outreach import (
    CAMPAIGN_ROOT,
    LOG_DIR,
    DAILY_CAPS,
    _load_state,
    CaptchaCooldown,
    DailyCapExceeded,
)

DRAFTS_DIR = CAMPAIGN_ROOT / "drafts"
REPORTS_DIR = CAMPAIGN_ROOT / "reports"
DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _write_draft_card(prospect: dict, action: str, draft: dict) -> Path:
    """Write a draft to drafts/ as an approval-queue card."""
    pid = prospect["prospect_id"]
    ts = _now().strftime("%Y%m%d-%H%M%S")
    p = DRAFTS_DIR / f"{pid}-{action}-{ts}.json"
    card = {
        "prospect_id": pid,
        "profile_url": prospect["profile_url"],
        "name": prospect["name"],
        "headline": prospect.get("headline", ""),
        "company": prospect.get("company"),
        "persona": prospect.get("persona"),
        "action": action,  # connect | msg1 | msg2 | msg3
        "draft_text": draft.get("text", ""),
        "chunks": draft.get("chunks") or [],
        "rationale": draft.get("rationale", ""),
        "risk_flags": draft.get("risk_flags", []),
        "classification": draft.get("classification", {}),
        "queued_at": _now_iso(),
        "status": "pending_approval",
    }
    p.write_text(json.dumps(card, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info(f"draft queued: {p.name}")
    return p


# --- Subcommand: ingest -------------------------------------------------------
REQUIRED_CSV_COLS = {"profile_url", "name", "persona"}


def cmd_ingest(args) -> int:
    """Read prospects CSV and init state files."""
    src = Path(args.csv)
    if not src.exists():
        log.error(f"CSV not found: {src}")
        return 1

    initted = 0
    skipped = 0
    with src.open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = REQUIRED_CSV_COLS - set(reader.fieldnames or [])
        if missing:
            log.error(f"CSV missing required cols: {missing}")
            return 1
        for row in reader:
            url = (row.get("profile_url") or "").strip()
            if not url or not url.startswith("http"):
                skipped += 1
                continue
            try:
                hooks = {}
                for k in ("specific_post_topic", "recent_signal", "company_recent_move"):
                    v = (row.get(k) or "").strip()
                    if v:
                        hooks[k] = v
                fit = int(row.get("fit_score") or 0)
                st.init_prospect(
                    url,
                    name=(row.get("name") or "").strip(),
                    headline=(row.get("headline") or "").strip(),
                    company=(row.get("company") or "").strip() or None,
                    persona=(row.get("persona") or "business").strip(),
                    fit_score=fit,
                    hooks=hooks,
                )
                initted += 1
            except Exception as e:
                log.warning(f"row failed: {row.get('profile_url')}: {e}")
                skipped += 1

    print(f"ingest: initted={initted} skipped={skipped}")
    return 0


# --- Subcommand: draft-connects ----------------------------------------------
def cmd_draft_connects(args) -> int:
    """Draft connection notes for all prospects in NEW or APPROVED state."""
    target_state = "APPROVED" if not args.include_new else None
    prospects = st.all_prospects() if not target_state else st.list_in_state(target_state)
    n = 0
    for p in prospects:
        if p["state"] not in {"NEW", "APPROVED"}:
            continue
        try:
            # Connect note is short — use the LLM with same drafter but slot="connect"
            from . import reply_drafter as d
            # Compose a connect-note prompt
            system = (
                f"{d.DRAFT_GUARD}\n\n"
                f"COMPANY: {d._company_context()}\n\n"
                f"You draft a single LinkedIn CONNECTION NOTE (≤200 chars, NO pitch).\n"
                f"Lead with a specific reference to their work or a mutual-pain hook.\n"
                f"End with an open question they'd want to answer.\n"
                f"Output plain text only."
            )
            persona = p.get("persona", "business")
            hooks = p.get("hooks", {})
            user = (
                f"Prospect: {p.get('name', '').split()[0] if p.get('name') else 'there'}\n"
                f"Headline: {p.get('headline', '')}\n"
                f"Company: {p.get('company') or 'n/a'}\n"
                f"Persona: {persona}\n"
                f"Hook (their topic / signal): {hooks.get('specific_post_topic') or hooks.get('recent_signal') or '[none]'}\n\n"
                f"Draft the connection note now."
            )
            text = d._llama_chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=0.5,
                max_tokens=600,
            ).strip()
            if len(text) > 200:
                text = text[:197] + "..."
            draft = {
                "text": text,
                "rationale": "connect note",
                "risk_flags": d._risk_check(text, persona),
            }
            st.add_draft(p, "connect", text, context={"persona": persona, "hooks": hooks})
            _write_draft_card(p, "connect", draft)
            n += 1
        except Exception as e:
            log.warning(f"draft failed for {p['prospect_id']}: {e}")
    print(f"draft-connects: {n} drafts queued")
    return 0


# --- Subcommand: check-inbox -------------------------------------------------
def cmd_check_inbox(args) -> int:
    """Pull recent DMs and draft next-message responses for any new replies."""
    from . import linkedin_actions_cdp as actions
    try:
        msgs = actions.pull_recent_messages_cdp(limit=args.limit)
    except CaptchaCooldown as e:
        log.error(f"COOLDOWN: {e}")
        return 2

    new_replies = 0
    drafted = 0
    for m in msgs:
        url = (m.get("profile_url") or "").split("?")[0]
        if not url:
            continue
        pid = st.prospect_id_from_url(url)
        prospect = st.load(pid)
        if not prospect:
            continue  # not a tracked prospect
        if prospect["state"] in st.TERMINAL:
            continue

        last_inbound = m.get("last_inbound_text") or ""
        # De-dupe: skip if this exact text was already recorded as a reply
        seen = {r["text"] for r in prospect.get("replies", [])}
        if not last_inbound or last_inbound in seen:
            continue

        classification = drafter.classify_reply(last_inbound)
        st.record_reply(prospect, last_inbound, classification=classification)
        new_replies += 1

        # Determine next slot
        last_sent = max(
            (k for k in prospect.get("sent", {})),
            key=lambda a: prospect["sent"][a].get("recorded_at", ""),
            default=None,
        )
        next_slot = {"msg1": "msg2", "msg2": "msg3"}.get(last_sent)
        if not next_slot or classification.get("category") in {"decline", "booked"}:
            continue  # terminal handled by record_reply

        draft = drafter.draft_response(prospect, last_inbound, next_slot)
        if draft.get("text"):
            st.add_draft(prospect, next_slot, draft["text"], context={"reply_to": last_inbound, "classification": classification})
            _write_draft_card(prospect, next_slot, draft)
            drafted += 1

    print(f"check-inbox: new_replies={new_replies} drafts_queued={drafted}")
    return 0


# --- Subcommand: check-accepts -----------------------------------------------
def cmd_check_accepts(args) -> int:
    """Detect accepted invitations (no longer in pending Sent list) and queue Msg1 drafts."""
    from . import linkedin_actions_cdp as actions
    try:
        result = actions.pull_pending_invitations_cdp()
    except CaptchaCooldown as e:
        log.error(f"COOLDOWN: {e}")
        return 2

    pending_urls = set(result.get("pending_profile_urls", []))
    accepts = 0
    drafts = 0
    for p in st.list_in_state("CONNECT_SENT"):
        url = p["profile_url"]
        if url not in pending_urls:
            # No longer pending -> assume accepted (or withdrawn — operator reviews)
            st.transition(p, "ACCEPTED", reason="not_in_pending_sent_list", by="accepts-poller")
            accepts += 1
            # Draft Msg1
            draft = drafter.draft_msg1(p)
            if draft.get("text"):
                st.add_draft(p, "msg1", draft["text"], context={"chunks": draft.get("chunks", [])})
                _write_draft_card(p, "msg1", draft)
                drafts += 1
    print(f"check-accepts: accepts={accepts} msg1_drafts={drafts}")
    return 0


# --- Subcommand: status ------------------------------------------------------
def cmd_status(args) -> int:
    sm = st.summary()
    cap_state = _load_state()
    counts = cap_state.get("counts", {})
    cooldown = cap_state.get("captcha_until")
    print("\n=== LinkedIn Outreach Status ===")
    print(f"\nProspect totals: {sm['total']}")
    for state_name, n in sm["by_state"].items():
        if n > 0:
            print(f"  {state_name:20s} {n}")
    print(f"\nToday's send counts vs caps:")
    for action, cap in DAILY_CAPS.items():
        used = counts.get(action, 0)
        bar = "#" * used + "." * (cap - used)
        print(f"  {action:15s} {used:3d}/{cap:3d}  [{bar}]")
    if cooldown:
        until = datetime.fromisoformat(cooldown)
        if until > _now():
            print(f"\n!!! CAPTCHA COOLDOWN active until {cooldown}")
    pending_drafts = list(DRAFTS_DIR.glob("*.json"))
    print(f"\nPending approval queue: {len(pending_drafts)} drafts")
    return 0


# --- Subcommand: daily-report ------------------------------------------------
def cmd_daily_report(args) -> int:
    """Write a markdown report of yesterday's activity to reports/<date>.md."""
    target = _now() - timedelta(days=1)
    date_str = target.strftime("%Y-%m-%d")
    start = datetime(target.year, target.month, target.day, tzinfo=timezone.utc)
    end = start + timedelta(days=1)

    sends: list[dict] = []
    sent_log = LOG_DIR / "sent.jsonl"
    if sent_log.exists():
        for line in sent_log.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                ts = datetime.fromisoformat(r["ts"])
                if start <= ts < end:
                    sends.append(r)
            except Exception:
                continue

    by_action: dict[str, int] = {}
    for s in sends:
        a = s.get("action", "?")
        by_action[a] = by_action.get(a, 0) + 1

    sm = st.summary()
    md = [
        f"# Outreach Report — {date_str}",
        "",
        "## Sends",
    ]
    for action, n in sorted(by_action.items()):
        md.append(f"- `{action}`: **{n}**")
    md.append("")
    md.append("## Current pipeline state")
    for state_name, n in sm["by_state"].items():
        if n > 0:
            md.append(f"- {state_name}: {n}")

    out = REPORTS_DIR / f"{date_str}.md"
    out.write_text("\n".join(md), encoding="utf-8")
    print(f"report written: {out}")
    return 0


# --- Subcommand: list-approvals ----------------------------------------------
def cmd_list_approvals(args) -> int:
    """Print pending approval-queue items so operator can review without dashboard."""
    cards = sorted(DRAFTS_DIR.glob("*.json"))
    if not cards:
        print("(no pending approvals)")
        return 0
    for p in cards:
        c = json.loads(p.read_text(encoding="utf-8"))
        print(f"\n--- {p.name} ---")
        print(f"  name:    {c.get('name')}")
        print(f"  action:  {c.get('action')}")
        print(f"  persona: {c.get('persona')}")
        if c.get("classification"):
            print(f"  reply_category: {c['classification'].get('category')}")
        flags = c.get("risk_flags") or []
        if flags:
            print(f"  RISK_FLAGS: {flags}")
        print(f"  draft:\n    {c.get('draft_text', '')}")
        if c.get("chunks"):
            for i, ch in enumerate(c["chunks"], 1):
                print(f"    chunk[{i}]: {ch}")
    return 0


# --- Main --------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="outreach_pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ingest = sub.add_parser("ingest", help="Ingest prospects from CSV")
    p_ingest.add_argument("csv")
    p_ingest.set_defaults(func=cmd_ingest)

    p_draft = sub.add_parser("draft-connects", help="Draft connect notes for new prospects")
    p_draft.add_argument("--include-new", action="store_true")
    p_draft.set_defaults(func=cmd_draft_connects)

    p_inbox = sub.add_parser("check-inbox", help="Pull DMs, classify, draft responses")
    p_inbox.add_argument("--limit", type=int, default=30)
    p_inbox.set_defaults(func=cmd_check_inbox)

    p_acc = sub.add_parser("check-accepts", help="Detect accepted invitations")
    p_acc.set_defaults(func=cmd_check_accepts)

    p_status = sub.add_parser("status", help="Print pipeline status")
    p_status.set_defaults(func=cmd_status)

    p_rep = sub.add_parser("daily-report", help="Write yesterday's report")
    p_rep.set_defaults(func=cmd_daily_report)

    p_app = sub.add_parser("list-approvals", help="Print pending approval cards")
    p_app.set_defaults(func=cmd_list_approvals)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
