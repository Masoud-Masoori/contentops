"""Interactive CLI approval queue for LinkedIn outreach drafts.

Workflow:
    python scripts/approve_drafts.py              # interactive — review each draft, Y/N/E
    python scripts/approve_drafts.py --auto       # auto-approve all drafts with no risk_flags
    python scripts/approve_drafts.py --dry-run    # navigate the flow but don't actually send

For each draft:
    Y / [Enter]   = approve & send (issues HMAC token, fires CDP action)
    E             = edit the draft text inline
    S             = skip (leave in queue)
    N             = reject (archive prospect, no future sends)
    Q             = quit
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("approve_drafts")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contentops.social.linkedin_outreach import issue_approval_token
from contentops.social.linkedin_actions_cdp import (
    connect_with_note_cdp,
    send_dm_cdp,
)
from contentops.social import outreach_state as st

CAMPAIGN_ROOT = Path(__file__).resolve().parents[1] / "data" / "campaigns" / "linkedin" / "outreach"
DRAFTS_DIR = CAMPAIGN_ROOT / "drafts"
APPROVED_DIR = CAMPAIGN_ROOT / "drafts" / "_approved"
REJECTED_DIR = CAMPAIGN_ROOT / "drafts" / "_rejected"
APPROVED_DIR.mkdir(parents=True, exist_ok=True)
REJECTED_DIR.mkdir(parents=True, exist_ok=True)

ACTION_SLOT_MAP = {
    "connect": ("connect_with_note_cdp", None),
    "msg1": ("send_dm_cdp", "msg1_sent"),
    "msg2": ("send_dm_cdp", "msg2_sent"),
    "msg3": ("send_dm_cdp", "msg3_sent"),
}


def _print_draft(card: dict) -> None:
    print("─" * 72)
    print(f"  name:     {card.get('name')}")
    print(f"  url:      {card.get('profile_url')}")
    print(f"  headline: {(card.get('headline') or '')[:120]}")
    print(f"  persona:  {card.get('persona')} | action: {card.get('action')}")
    flags = card.get("risk_flags") or []
    if flags:
        print(f"  ⚠️  flags: {flags}")
    if card.get("classification"):
        print(f"  reply_category: {card['classification'].get('category')}")
    print(f"  draft:\n    {card.get('draft_text', '')}")
    chunks = card.get("chunks") or []
    if chunks:
        for i, ch in enumerate(chunks, 1):
            print(f"    chunk[{i}]: {ch}")
    print(f"  chars: {len(card.get('draft_text', ''))}")


def _fire_action(card: dict, *, dry_run: bool) -> dict:
    """Issue an approval token and call the right send function."""
    action = card.get("action")
    fn_name, slot = ACTION_SLOT_MAP.get(action, (None, None))
    if not fn_name:
        return {"status": "unknown_action", "action": action}

    profile_url = card["profile_url"]
    text = card.get("draft_text", "")
    chunks = card.get("chunks") or None

    # Token scope must match what the send function passes to _verify_token
    import hashlib
    if action == "connect":
        payload_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
        token = issue_approval_token(profile_url, "connect_sent", payload_hash)
        return connect_with_note_cdp(profile_url, text, approval_token=token, dry_run=dry_run)
    else:
        full = "\n\n".join(chunks) if chunks else text
        payload_hash = hashlib.sha256(full.encode()).hexdigest()[:16]
        token = issue_approval_token(profile_url, slot, payload_hash)
        return send_dm_cdp(
            profile_url, text,
            approval_token=token, msg_slot=slot, chunks=chunks, dry_run=dry_run,
        )


def cmd(args) -> int:
    drafts = sorted([p for p in DRAFTS_DIR.glob("*.json") if "_approved" not in str(p) and "_rejected" not in str(p)])
    if not drafts:
        print("(no pending drafts)")
        return 0

    print(f"\n{len(drafts)} pending drafts. Mode: {'AUTO' if args.auto else 'INTERACTIVE'}{' [DRY RUN]' if args.dry_run else ''}\n")

    approved_n = rejected_n = skipped_n = sent_ok = sent_fail = 0
    for i, draft_path in enumerate(drafts, 1):
        try:
            card = json.loads(draft_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[{i}] CORRUPT: {draft_path.name}: {e}")
            continue

        print(f"\n[{i}/{len(drafts)}]")
        _print_draft(card)

        if args.auto:
            if card.get("risk_flags"):
                print("  -> SKIP (risk_flags present, auto mode requires clean drafts)")
                skipped_n += 1
                continue
            choice = "y"
        else:
            try:
                choice = input("\n  approve [y] / edit [e] / skip [s] / reject [n] / quit [q] > ").strip().lower() or "y"
            except (EOFError, KeyboardInterrupt):
                print("\n(aborted)")
                break

        if choice == "q":
            break

        if choice == "n":
            # Archive prospect
            pid = card.get("prospect_id")
            sp = st.load(pid)
            if sp:
                st.transition(sp, "ARCHIVED", reason="operator_rejected_draft", by="operator")
            draft_path.replace(REJECTED_DIR / draft_path.name)
            rejected_n += 1
            print("  -> rejected & archived")
            continue

        if choice == "s":
            skipped_n += 1
            print("  -> skipped")
            continue

        if choice == "e":
            print("  current draft:")
            print(f"    {card.get('draft_text', '')}")
            try:
                new_text = input("  new text (≤200 for connect, ≤600 for DMs)\n  > ").strip()
            except (EOFError, KeyboardInterrupt):
                continue
            if new_text:
                card["draft_text"] = new_text
                card["edited_by"] = "operator"
                draft_path.write_text(json.dumps(card, indent=2, ensure_ascii=False), encoding="utf-8")
                # Recompute hash on next fire
            else:
                print("  (empty input — keeping original)")
            # Fall through to approval prompt
            try:
                confirm = input(f"  approve edited draft? [Y/n] > ").strip().lower() or "y"
            except (EOFError, KeyboardInterrupt):
                continue
            if confirm != "y":
                skipped_n += 1
                continue

        # APPROVE
        try:
            result = _fire_action(card, dry_run=args.dry_run)
            approved_n += 1
            if result.get("status") in {"sent", "pending_button", "dry_run_clicked_connect", "dry_run_opened_dm"}:
                sent_ok += 1
                print(f"  ✅ {result.get('status')}")
                # Move card to _approved
                card["fired_at"] = result.get("ts", "")
                card["fire_result"] = result
                (APPROVED_DIR / draft_path.name).write_text(json.dumps(card, indent=2, ensure_ascii=False), encoding="utf-8")
                draft_path.unlink()
                # State transition
                pid = card.get("prospect_id")
                sp = st.load(pid)
                if sp:
                    st.record_sent(sp, card.get("action"), result)
            else:
                sent_fail += 1
                print(f"  ❌ status={result.get('status')}")
        except Exception as e:
            sent_fail += 1
            print(f"  ❌ exception: {type(e).__name__}: {e}")

    print(f"\n=== SUMMARY ===")
    print(f"  approved (fired):    {approved_n}")
    print(f"  ✅ ok:               {sent_ok}")
    print(f"  ❌ fail:             {sent_fail}")
    print(f"  rejected:            {rejected_n}")
    print(f"  skipped:             {skipped_n}")
    return 0 if sent_fail == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive approval queue for LinkedIn outreach drafts")
    parser.add_argument("--auto", action="store_true", help="Auto-approve all drafts with no risk_flags")
    parser.add_argument("--dry-run", action="store_true", help="Navigate the flow but don't actually send")
    args = parser.parse_args()
    return cmd(args)


if __name__ == "__main__":
    sys.exit(main())
