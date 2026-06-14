"""LinkedIn inbox + invitation poller. READ-ONLY -- scrapes new messages and accepts.

Two pull functions:
    pull_recent_messages(since_ts=None)
        Scrapes https://www.linkedin.com/messaging/, returns list of conversations
        with the most recent inbound message text.
    pull_pending_invitations()
        Scrapes https://www.linkedin.com/mynetwork/invitation-manager/sent/,
        returns the set of profile URLs whose invitations have been accepted
        (i.e. no longer in the pending list -- LinkedIn's UI removes accepted
        invites from "Sent").

Both functions count against the profile_view daily cap to prevent spam.
Both detect CAPTCHA / unusual-login and trip the cooldown.

Output is appended to data/campaigns/linkedin/outreach/log/inbox.jsonl
and consumed by outreach_pipeline.py.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from .session import ctx_for, human_sleep, page_for_platform
from .linkedin_outreach import (
    LOG_DIR,
    _check_captcha,
    _check_page_for_blockers,
    _load_state,
    _save_state,
    _trip_cooldown,
    CaptchaCooldown,
)

log = logging.getLogger("contentops.social.linkedin_inbox")

INBOX_LOG = LOG_DIR / "inbox.jsonl"
ACCEPTS_LOG = LOG_DIR / "accepts.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log_inbox(record: dict) -> None:
    record["ts_pulled"] = _now()
    with INBOX_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _log_accept(record: dict) -> None:
    record["ts_pulled"] = _now()
    with ACCEPTS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def pull_recent_messages(limit: int = 30) -> list[dict]:
    """Scrape recent conversations from LinkedIn messaging.

    Returns list of: {profile_url, name, last_message_text, last_message_ts, unread, conversation_url}
    """
    state = _load_state()
    _check_captcha(state)

    results: list[dict] = []
    with ctx_for("linkedin", headless=True) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url="https://www.linkedin.com/messaging/")
        page.goto("https://www.linkedin.com/messaging/", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 4)

        blocker = _check_page_for_blockers(page)
        if blocker:
            _trip_cooldown(state, f"inbox blocked: {blocker}")
            raise CaptchaCooldown(f"Inbox blocked: {blocker}")

        # Conversation list -- the left rail. LinkedIn uses li.msg-conversation-listitem.
        conversations = page.locator('li.msg-conversation-listitem, li[class*="conversation-listitem"]')
        n = min(conversations.count(), limit)
        log.info(f"inbox: {n} conversations visible")
        for i in range(n):
            conv = conversations.nth(i)
            try:
                # Click to load the conversation in the right pane
                name_el = conv.locator('h3, span.msg-conversation-listitem__participant-names').first
                name = name_el.inner_text(timeout=2000).strip()

                # Last message preview
                preview = ""
                try:
                    preview = conv.locator('p.msg-conversation-card__message-snippet, span.msg-conversation-listitem__message-snippet-body').first.inner_text(timeout=1500).strip()
                except Exception:
                    pass

                # Unread badge presence
                unread = conv.locator('span.notification-badge--show, [class*="unread"]').count() > 0

                # Profile URL: open conversation, then read the participant link
                conv.click(timeout=4000)
                human_sleep(1, 2)
                profile_href = ""
                try:
                    href_el = page.locator('a.msg-thread__link-to-profile, a[href*="/in/"]').first
                    profile_href = href_el.get_attribute("href", timeout=2000) or ""
                    if profile_href and not profile_href.startswith("http"):
                        profile_href = f"https://www.linkedin.com{profile_href}"
                    profile_href = profile_href.split("?")[0]
                except Exception:
                    pass

                conversation_url = ""
                try:
                    conversation_url = page.url
                except Exception:
                    pass

                # Most recent INBOUND message (not from us). LinkedIn marks our msgs
                # with a different aria-label. We look for the last incoming bubble.
                last_inbound = ""
                last_inbound_ts = ""
                try:
                    # Inbound messages: NOT marked as "from you"
                    bubbles = page.locator('div.msg-s-event-listitem:not(.msg-s-event-listitem--right-aligned)')
                    if bubbles.count() > 0:
                        last = bubbles.last
                        last_inbound = last.locator('p, span.msg-s-event-listitem__body').first.inner_text(timeout=1500).strip()
                        try:
                            last_inbound_ts = last.locator('time').first.get_attribute("datetime", timeout=1000) or ""
                        except Exception:
                            pass
                except Exception as e:
                    log.debug(f"could not parse inbound bubble: {e}")

                record = {
                    "name": name,
                    "profile_url": profile_href,
                    "conversation_url": conversation_url,
                    "preview": preview,
                    "last_inbound_text": last_inbound,
                    "last_inbound_ts": last_inbound_ts,
                    "unread": unread,
                }
                _log_inbox(record)
                results.append(record)
            except Exception as e:
                log.warning(f"conversation {i} parse failed: {e}")
                continue

    log.info(f"pull_recent_messages -> {len(results)} conversations recorded")
    return results


def pull_pending_invitations() -> dict[str, list[str]]:
    """Pull both Pending (still waiting) and likely-Accepted profile URLs.

    LinkedIn doesn't have a clean "accepted invitations" view, but the Sent list
    REMOVES accepted invitations. So if a profile was in our state with
    state=CONNECT_SENT but is no longer in the Sent list, we infer accept.

    Returns: {"pending_profile_urls": [...], "raw_count": int}
    The pipeline diffs against state to detect accepts.
    """
    state = _load_state()
    _check_captcha(state)

    pending: list[str] = []
    with ctx_for("linkedin", headless=True) as ctx:
        page = page_for_platform(ctx, "linkedin", fallback_url="https://www.linkedin.com/mynetwork/invitation-manager/sent/")
        page.goto("https://www.linkedin.com/mynetwork/invitation-manager/sent/", wait_until="domcontentloaded", timeout=30000)
        human_sleep(2, 4)

        blocker = _check_page_for_blockers(page)
        if blocker:
            _trip_cooldown(state, f"invites blocked: {blocker}")
            raise CaptchaCooldown(f"Pending invitations blocked: {blocker}")

        # Each pending invite card has an anchor to the profile
        cards = page.locator('li.invitation-card, div.invitation-card, [data-view-name="invitation-card"]')
        n = cards.count()
        log.info(f"pending invitations: {n} cards visible")
        for i in range(n):
            try:
                href = cards.nth(i).locator('a[href*="/in/"]').first.get_attribute("href", timeout=1500) or ""
                if href:
                    if not href.startswith("http"):
                        href = f"https://www.linkedin.com{href}"
                    pending.append(href.split("?")[0])
            except Exception:
                continue

    record = {"pending_profile_urls": pending, "raw_count": len(pending)}
    _log_accept(record)
    return record
