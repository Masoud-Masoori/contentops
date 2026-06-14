"""CDP-based LinkedIn actions: connect, DM, inbox pull, invitation poll.

Replaces the Playwright versions in linkedin_outreach.py and linkedin_inbox.py
which hang on the operator's Chrome (verified 2026-05-15). All functions here
talk to Chrome's debug port directly via cdp_lite + minimal JS injected into
the target tab.

Public:
    connect_with_note_cdp(profile_url, note, *, approval_token)        # capped, gated
    send_dm_cdp(profile_url, message, *, approval_token, msg_slot)     # capped, gated, supports chunks
    pull_recent_messages_cdp(limit=30)                                 # READ-ONLY
    pull_pending_invitations_cdp()                                     # READ-ONLY

Humanization layer: per-char typing delay 30-80ms, per-action pauses 1-3s,
30-90s gap between chunked Real Chat Mode sub-messages.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from datetime import datetime, timezone
from typing import Any

from . import cdp_lite
from .linkedin_outreach import (
    DAILY_CAPS,
    GAP_RANGES_SEC,
    LOG_DIR,
    _bump_state,
    _check_captcha,
    _check_cap,
    _enforce_gap,
    _load_state,
    _log_action,
    _save_state,
    _trip_cooldown,
    _verify_token,
    CaptchaCooldown,
    DailyCapExceeded,
    InvalidApprovalToken,
)

log = logging.getLogger("contentops.social.linkedin_actions_cdp")

INBOX_LOG = LOG_DIR / "inbox.jsonl"
ACCEPTS_LOG = LOG_DIR / "accepts.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Page blocker detection (CAPTCHA / login / "can't send") ----------------
BLOCKER_PHRASES_JS = """
(() => {
  const url = location.href || '';
  // Hard signals — these ARE blockers, not maybes
  if (/\\/uas\\/login/i.test(url)) return "login_redirect";
  if (/\\/checkpoint/i.test(url)) return "checkpoint_redirect";

  // Real CAPTCHA always has a recaptcha iframe OR a form with captcha-related class/id
  const captchaIframe = document.querySelector('iframe[src*="recaptcha"], iframe[src*="captcha"], iframe[title*="recaptcha" i]');
  if (captchaIframe) {
    const r = captchaIframe.getBoundingClientRect();
    if (r.width > 50 && r.height > 50) return "captcha_iframe";
  }
  const captchaForm = document.querySelector('[id*="captcha"][role], [data-test*="captcha"], form[action*="captcha"]');
  if (captchaForm) return "captcha_form";

  // "Verify you're human" / "security check" must be in a prominent header/h1/h2, not body text
  const headings = document.querySelectorAll('h1, h2, [role="heading"]');
  for (const h of headings) {
    const t = (h.textContent || '').trim().toLowerCase();
    if (t.includes("verify you") || t.includes("security check") || t.includes("quick security check") || t.includes("take a quick break")) {
      return "blocker_heading:" + t.slice(0, 60);
    }
  }

  // "Invitation can't be sent" / "weekly limit" must appear in a dialog or alert
  const alerts = document.querySelectorAll('[role="alert"], [role="dialog"], .artdeco-toast-item, .artdeco-inline-feedback');
  for (const a of alerts) {
    const r = a.getBoundingClientRect();
    if (r.width <= 0) continue;
    const t = (a.textContent || '').toLowerCase();
    if (t.includes("invitation can't be sent") || t.includes("reached the limit") || t.includes("weekly limit") || t.includes("unusual login")) {
      return "blocker_alert:" + t.slice(0, 60);
    }
  }
  return null;
})()
"""


def _check_blocked(tab_id: str) -> str | None:
    try:
        return cdp_lite.eval_in_tab(tab_id, BLOCKER_PHRASES_JS)
    except Exception:
        return None


# --- Click and type helpers ---------------------------------------------------
def _click_visible(tab_id: str, selector: str, *, timeout: float = 8.0, text_contains: str | None = None) -> bool:
    """Find a visible element matching selector (and optionally containing text), click it.

    Note: standard CSS doesn't support Playwright's :has-text() — so we filter by
    textContent in JS instead. selector should be plain CSS (no :has-text).
    text_contains is matched case-insensitively against textContent OR aria-label.
    """
    text_filter = json.dumps((text_contains or "").lower())
    js = f"""
    (() => {{
      const sel = {json.dumps(selector)};
      const tf  = {text_filter};
      const candidates = Array.from(document.querySelectorAll(sel));
      for (const el of candidates) {{
        if (tf) {{
          const txt = ((el.textContent || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
          if (txt.indexOf(tf) < 0) continue;
        }}
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && !el.disabled) {{
          el.scrollIntoView({{block: 'center', behavior: 'instant'}});
          el.click();
          return true;
        }}
      }}
      return false;
    }})()
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ok = cdp_lite.eval_in_tab(tab_id, js, timeout=5)
            if ok:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def _click_profile_more_then_connect(tab_id: str) -> str:
    """For 3rd-degree connections: click profile-area More button, then Connect in dropdown.

    Returns a status string for logging.
    """
    # Find the More button positioned immediately after the Message/Follow buttons.
    # Strategy: locate Message button, walk its action-bar ancestor, find sibling 'More' button.
    open_more_js = """
    (() => {
      // Look for the Message button (aria-label = "Message <Name>")
      const msg = document.querySelector('button[aria-label^="Message "]');
      if (!msg) return 'no_message_button';
      // Walk up to the action-bar container (the closest ancestor with multiple buttons)
      let bar = msg.parentElement;
      for (let hops = 0; hops < 6 && bar; hops++) {
        const btns = bar.querySelectorAll(':scope > button, :scope > div > button');
        if (btns.length >= 2) break;
        bar = bar.parentElement;
      }
      if (!bar) return 'no_action_bar';
      // Find a button in this bar whose visible text == "More" (case-insensitive)
      const candidates = bar.querySelectorAll('button');
      for (const b of candidates) {
        const txt = (b.textContent || '').trim().toLowerCase();
        const al  = (b.getAttribute('aria-label') || '').toLowerCase();
        if (txt === 'more' || txt.endsWith('more') || al.includes('more actions') || al === 'more') {
          const r = b.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) {
            b.scrollIntoView({block: 'center'});
            b.click();
            return 'more_clicked';
          }
        }
      }
      return 'more_button_not_in_bar';
    })()
    """
    try:
        status = cdp_lite.eval_in_tab(tab_id, open_more_js, timeout=6)
    except Exception as e:
        return f"more_exception:{e}"

    if status != "more_clicked":
        return status

    cdp_lite.sleep_human(0.8, 1.2)

    # Now look for "Connect" inside the open dropdown
    click_connect_js = """
    (() => {
      // Dropdown items can be div[role=button], li[role=menuitem], or button
      const menuItems = document.querySelectorAll(
        'div[role="button"], li[role="menuitem"], button, span[role="button"], a[role="button"]'
      );
      for (const el of menuItems) {
        const txt = (el.textContent || '').trim().toLowerCase();
        const al  = (el.getAttribute('aria-label') || '').toLowerCase();
        if (txt === 'connect' || al.startsWith('connect ') || al.includes('to connect') || al.startsWith('invite ')) {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) {
            el.scrollIntoView({block: 'center'});
            el.click();
            return 'connect_clicked';
          }
        }
      }
      return 'connect_not_in_dropdown';
    })()
    """
    try:
        status2 = cdp_lite.eval_in_tab(tab_id, click_connect_js, timeout=6)
    except Exception as e:
        return f"dropdown_exception:{e}"
    return status2


def _type_into_contenteditable(tab_id: str, selector: str, text: str,
                                per_char_delay_ms_min: int = 30,
                                per_char_delay_ms_max: int = 80) -> bool:
    """Focus a Quill/contenteditable element and type text via execCommand+events.

    LinkedIn uses Quill (ql-editor) for the DM compose and Add-note textarea.
    document.execCommand('insertText') triggers the right event chain.
    """
    focus_js = f"""
    (() => {{
      const el = document.querySelector({json.dumps(selector)});
      if (!el) return false;
      el.focus();
      el.click();
      return true;
    }})()
    """
    try:
        ok = cdp_lite.eval_in_tab(tab_id, focus_js, timeout=4)
        if not ok:
            return False
    except Exception:
        return False
    time.sleep(0.4 + random.random() * 0.4)

    # Type character by character with human-like delay
    for ch in text:
        # Escape backslash and quote for the JS string
        safe = ch.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "")
        type_js = f"""
        (() => {{
          const el = document.activeElement;
          if (!el) return false;
          try {{
            document.execCommand('insertText', false, '{safe}');
            return true;
          }} catch(e) {{
            // Fallback: set innerText / dispatch input event
            el.textContent = (el.textContent || '') + {json.dumps(ch)};
            el.dispatchEvent(new InputEvent('input', {{bubbles: true, inputType: 'insertText', data: {json.dumps(ch)}}}));
            return true;
          }}
        }})()
        """
        try:
            cdp_lite.eval_in_tab(tab_id, type_js, timeout=3)
        except Exception:
            pass
        time.sleep((per_char_delay_ms_min + random.random() * (per_char_delay_ms_max - per_char_delay_ms_min)) / 1000)
    return True


def _type_into_textarea(tab_id: str, selector: str, text: str) -> bool:
    """Native textarea (the connection-note 'Add a note' field). Uses native setter."""
    js = f"""
    (() => {{
      const el = document.querySelector({json.dumps(selector)});
      if (!el) return false;
      el.focus();
      const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
      nativeSetter.call(el, {json.dumps(text)});
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
      el.dispatchEvent(new Event('change', {{bubbles: true}}));
      return true;
    }})()
    """
    try:
        return bool(cdp_lite.eval_in_tab(tab_id, js, timeout=4))
    except Exception:
        return False


# --- Action: connect with note -----------------------------------------------
def connect_with_note_cdp(
    profile_url: str,
    note: str,
    *,
    approval_token: str,
    operator: str = "youraccount",
    campaign_id: str = "2026-05-15-yourbrand-launch",
    dry_run: bool = False,
) -> dict:
    """Send a connection request with a custom note via raw CDP. Requires approval_token.

    Flow on LinkedIn profile page:
      1. Navigate to profile
      2. Click primary "Connect" button (or under "More" menu if hidden)
      3. Click "Add a note"
      4. Type the note into textarea[name="message"] (humanized)
      5. Click "Send"
      6. Verify success ("Your invitation was sent" or button changes to "Pending")
    """
    if len(note) > 200:
        raise ValueError(f"Note must be ≤200 chars, got {len(note)}")
    payload_hash = hashlib.sha256(note.encode()).hexdigest()[:16]
    if not _verify_token(approval_token, profile_url, "connect_sent", payload_hash, operator):
        raise InvalidApprovalToken("approval_token invalid or wrong scope")

    state = _load_state()
    _check_captcha(state)
    _check_cap(state, "connect_sent")
    _enforce_gap(state, "connect_sent")

    result = {
        "campaign": campaign_id,
        "action": "connect_sent",
        "profile_url": profile_url,
        "note_hash": payload_hash,
        "operator": operator,
        "status": "pending",
        "dry_run": dry_run,
    }

    tab = cdp_lite.new_tab(profile_url)
    tab_id = tab["id"]
    try:
        cdp_lite.wait_for(tab_id, "location.href.includes('linkedin.com/in/') && document.readyState === 'complete'", timeout=25)
        # LinkedIn lazy-loads the profile action bar AFTER readyState=complete.
        cdp_lite.wait_for(
            tab_id,
            "Array.from(document.querySelectorAll('button')).some(b => /^(connect|pending|message|follow)$/i.test((b.textContent||'').trim()))",
            timeout=15,
        )
        # HUMAN DWELL — scroll, read, look at the profile for 15-45s before any action.
        # Per LinkedIn restriction 2026-05-22: instant-click-after-load is the
        # #1 behavioral tell of automation. Real users dwell 10-30s on a profile.
        cdp_lite.human_dwell(tab_id, min_s=15, max_s=45)

        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"profile_blocked: {blocked}")
            result["status"] = "cooldown"
            _log_action(result)
            raise CaptchaCooldown(f"Profile blocked: {blocked}")

        # 1. Click Connect — must match the PROFILE OWNER's button, not any random
        # "Invite X to connect" in suggested-people sidebar.
        find_connect_js = """
        (() => {
          // Get profile owner's name from H1 in main content area
          const nameEl = document.querySelector('main h1, h1.text-heading-xlarge, section h1');
          const ownerName = nameEl ? (nameEl.textContent || '').trim().replace(/\\s+/g, ' ') : '';
          const ownerLower = ownerName.toLowerCase();

          // PASS 1: Exact aria-label match — "Invite <ownerName> to connect"
          if (ownerLower) {
            for (const b of document.querySelectorAll('button')) {
              if (b.disabled) continue;
              const al = (b.getAttribute('aria-label') || '').toLowerCase();
              if (al.startsWith('invite ') && al.endsWith(' to connect')) {
                const middle = al.substring(7, al.length - 11);
                // Match if the owner's first 12 chars appear in the aria-label name
                if (middle && ownerLower.substring(0, 12) && middle.includes(ownerLower.substring(0, 12))) {
                  return b;
                }
              }
            }
          }

          // PASS 2: Scope to profile top-card section — Connect button NEAR the H1
          if (nameEl) {
            let scope = nameEl.parentElement;
            for (let hops = 0; hops < 8 && scope; hops++) {
              const candidates = scope.querySelectorAll('button');
              for (const b of candidates) {
                if (b.disabled) continue;
                const t = (b.textContent || '').trim().toLowerCase();
                if (t === 'connect') return b;
              }
              scope = scope.parentElement;
              // Stop walking once we hit a giant scope (whole main) so we don't grab sidebar
              if (scope && (scope.tagName === 'MAIN' || scope.tagName === 'BODY')) {
                // One more pass at main, then stop
                const final = scope.querySelectorAll('button');
                for (const b of final) {
                  if (b.disabled) continue;
                  const t = (b.textContent || '').trim().toLowerCase();
                  const al = (b.getAttribute('aria-label') || '').toLowerCase();
                  // Within main, accept Connect ONLY if aria-label includes "to connect"
                  // (rules out random Connect buttons in feed/sidebar)
                  if (t === 'connect' && al.includes('to connect')) {
                    // Check name match again — must be owner's name
                    if (ownerLower && al.includes(ownerLower.substring(0, 12))) return b;
                  }
                }
                break;
              }
            }
          }
          return null;
        })()
        """
        direct_status = cdp_lite.click_humanlike(tab_id, find_connect_js)
        log.info(f"direct connect click (trusted): {direct_status}")
        clicked = direct_status == "click_dispatched"

        if not clicked:
            # 3rd-degree path: profile More button -> Connect in dropdown
            mr = _click_profile_more_then_connect(tab_id)
            log.info(f"more->connect result: {mr}")
            clicked = (mr == "connect_clicked")
        if not clicked:
            result["status"] = "connect_button_not_found"
            _log_action(result)
            return result
        cdp_lite.sleep_human(1.5, 2)

        if dry_run:
            result["status"] = "dry_run_clicked_connect"
            _log_action(result)
            return result

        # 2. Click "Add a note" via trusted click
        find_addnote_js = """
        (() => {
          const dialog = document.querySelector('div[role="dialog"], div.artdeco-modal__content') || document;
          const buttons = dialog.querySelectorAll('button');
          for (const b of buttons) {
            const t = (b.textContent || '').trim().toLowerCase();
            const al = (b.getAttribute('aria-label') || '').toLowerCase();
            if (t.includes('add a note') || al.includes('add a note')) {
              if (!b.disabled) return b;
            }
          }
          return null;
        })()
        """
        addnote_status = cdp_lite.click_humanlike(tab_id, find_addnote_js)
        log.info(f"add-a-note click (humanlike): {addnote_status}")
        cdp_lite.sleep_human(1.2, 1.8)  # pause to "read" the dialog

        # 3. Click into the note textarea (trusted click for focus) then type via Input.insertText
        find_note_field_js = """
        (() => {
          const dialog = document.querySelector('div[role="dialog"], div.artdeco-modal__content') || document;
          let t = dialog.querySelector('textarea[name="message"], textarea#custom-message');
          if (!t) t = dialog.querySelector('textarea');
          if (!t) t = dialog.querySelector('div[contenteditable="true"]');
          return t || null;
        })()
        """
        focus_status = cdp_lite.click_humanlike(tab_id, find_note_field_js)
        log.info(f"note field focus (humanlike): {focus_status}")
        if focus_status == "click_dispatched":
            cdp_lite.sleep_human(0.6, 1.2)  # tiny "ok, what do I want to say" beat
            typed_ok = cdp_lite.type_humanlike(tab_id, note)
            type_status = f"typed:{typed_ok}"
        else:
            type_status = f"focus_failed:{focus_status}"
        log.info(f"type status: {type_status}")
        cdp_lite.sleep_human(0.8, 1.2)

        # HARD RULE: never click Send if the note wasn't typed.
        # See: rule_linkedin_always_connect_with_note. Better to abort + log than
        # send a bare "Connect" request without our personalized hook.
        if type_status != "typed:True":
            result["status"] = "note_not_typed_abort"
            result["type_status"] = type_status
            log.warning(f"ABORT: note not typed (status={type_status}) — refusing to send bare connect")
            _log_action(result)
            return result

        # 4. Click Send via trusted click
        find_send_js = """
        (() => {
          const dialog = document.querySelector('div[role="dialog"], div.artdeco-modal__content') || document;
          const candidates = dialog.querySelectorAll('button:not([disabled])');
          for (const b of candidates) {
            const t = (b.textContent || '').trim().toLowerCase();
            const al = (b.getAttribute('aria-label') || '').toLowerCase();
            const lower = t + ' ' + al;
            if (lower.includes('send') && !lower.includes('cancel') && !lower.includes('without')) {
              return b;
            }
          }
          return null;
        })()
        """
        # Pause to "review" the note before sending
        cdp_lite.sleep_human(1.5, 3.5)
        send_status = cdp_lite.click_humanlike(tab_id, find_send_js)
        log.info(f"send click (humanlike): {send_status}")
        if send_status != "click_dispatched":
            result["status"] = "send_button_not_found"
            result["type_status"] = type_status
            result["send_status_detail"] = send_status
            _log_action(result)
            return result
        cdp_lite.sleep_human(2.5, 2.5)

        # 5. Verify success
        verify_js = """
        (() => {
          const t = (document.body && document.body.textContent || '').toLowerCase();
          if (t.includes('invitation sent') || t.includes('your invitation')) return 'sent';
          const pending = document.querySelector('button:has-text("Pending"), span:has-text("Pending")');
          if (pending) return 'pending_button';
          return 'unknown';
        })()
        """
        try:
            confirm = cdp_lite.eval_in_tab(tab_id, verify_js, timeout=4)
        except Exception:
            confirm = "unknown"

        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"post_send_blocker: {blocked}")
            result["status"] = "blocked"
            _log_action(result)
            raise CaptchaCooldown(f"Post-send blocker: {blocked}")

        result["status"] = confirm if confirm in {"sent", "pending_button"} else "uncertain"
        _bump_state(state, "connect_sent")
        _log_action(result)
        return result

    finally:
        cdp_lite.sleep_human(1.5, 1.5)
        cdp_lite.close_tab(tab_id)


# --- Action: send DM ---------------------------------------------------------
def send_dm_cdp(
    profile_url: str,
    message: str,
    *,
    approval_token: str,
    operator: str = "youraccount",
    campaign_id: str = "2026-05-15-yourbrand-launch",
    msg_slot: str = "msg1_sent",
    chunks: list[str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Send a DM via CDP. If chunks is given, sends each as a separate message 30-90s apart
    (La Growth Machine Real Chat Mode — doubles reply rate).

    msg_slot must be one of: msg1_sent | msg2_sent | msg3_sent.
    """
    if msg_slot not in {"msg1_sent", "msg2_sent", "msg3_sent"}:
        raise ValueError(f"msg_slot must be msg1/2/3_sent")

    full_msg = "\n\n".join(chunks) if chunks else message
    payload_hash = hashlib.sha256(full_msg.encode()).hexdigest()[:16]
    if not _verify_token(approval_token, profile_url, msg_slot, payload_hash, operator):
        raise InvalidApprovalToken("approval_token invalid or wrong scope")

    state = _load_state()
    _check_captcha(state)
    _check_cap(state, msg_slot)
    _enforce_gap(state, msg_slot)

    result = {
        "campaign": campaign_id,
        "action": msg_slot,
        "profile_url": profile_url,
        "msg_hash": payload_hash,
        "operator": operator,
        "status": "pending",
        "dry_run": dry_run,
        "chunked": bool(chunks),
    }

    tab = cdp_lite.new_tab(profile_url)
    tab_id = tab["id"]
    try:
        cdp_lite.wait_for(tab_id, "document.readyState === 'complete'", timeout=25)
        cdp_lite.sleep_human(2, 3)

        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"profile_blocked: {blocked}")
            result["status"] = "cooldown"
            _log_action(result)
            raise CaptchaCooldown(f"Profile blocked: {blocked}")

        # Click Message button
        clicked = _click_visible(
            tab_id,
            'button[aria-label*="Message" i]:not([disabled]), a[aria-label*="Message" i]',
            timeout=8,
        )
        if not clicked:
            result["status"] = "message_button_not_found"
            _log_action(result)
            return result
        cdp_lite.sleep_human(1.5, 1.5)

        if dry_run:
            result["status"] = "dry_run_opened_dm"
            _log_action(result)
            return result

        # Send each chunk (or the whole message as one chunk if none given)
        to_send = chunks if chunks else [message]
        for i, chunk in enumerate(to_send):
            if i > 0:
                # Real Chat Mode gap
                gap = 30 + random.random() * 60
                log.info(f"chunk {i}: sleeping {gap:.0f}s before next message")
                time.sleep(gap)

            # Type into Quill editor
            ok = _type_into_contenteditable(
                tab_id,
                'div.msg-form__contenteditable[contenteditable="true"], div[role="textbox"][contenteditable="true"]',
                chunk,
            )
            if not ok:
                result["status"] = f"type_failed_chunk_{i}"
                _log_action(result)
                return result
            cdp_lite.sleep_human(0.8, 1.2)

            sent = _click_visible(
                tab_id,
                'button.msg-form__send-button, button[aria-label*="Send" i]:not([disabled])',
                timeout=5,
            )
            if not sent:
                result["status"] = f"send_failed_chunk_{i}"
                _log_action(result)
                return result
            cdp_lite.sleep_human(1.5, 2)

            blocked = _check_blocked(tab_id)
            if blocked:
                _trip_cooldown(state, f"mid_send_blocker: {blocked}")
                result["status"] = "blocked"
                _log_action(result)
                raise CaptchaCooldown(f"Mid-send blocker: {blocked}")

        result["status"] = "sent"
        result["chunks_sent"] = len(to_send)
        _bump_state(state, msg_slot)
        _log_action(result)
        return result

    finally:
        cdp_lite.sleep_human(1, 1.5)
        cdp_lite.close_tab(tab_id)


# --- Inbox poll: pull recent messages ----------------------------------------
INBOX_SCRAPE_JS = r"""
(() => {
  const out = [];
  // Wait briefly for the list to populate
  const items = document.querySelectorAll('li.msg-conversation-listitem, li[class*="conversation-listitem"]');
  items.forEach(item => {
    try {
      const nameEl = item.querySelector('h3, span.msg-conversation-listitem__participant-names, .msg-conversation-card__participant-names');
      const previewEl = item.querySelector('p.msg-conversation-card__message-snippet, span.msg-conversation-listitem__message-snippet-body, .msg-conversation-listitem__message-snippet');
      const linkEl = item.querySelector('a[href*="/messaging/thread/"]');
      const unreadEl = item.querySelector('[class*="unread"], .notification-badge--show');
      const timeEl = item.querySelector('time');
      out.push({
        name: (nameEl ? nameEl.textContent : '').trim().replace(/\s+/g, ' '),
        preview: (previewEl ? previewEl.textContent : '').trim().replace(/\s+/g, ' '),
        thread_url: linkEl ? (linkEl.href.startsWith('http') ? linkEl.href : ('https://www.linkedin.com' + linkEl.getAttribute('href'))) : '',
        unread: !!unreadEl,
        time_attr: timeEl ? (timeEl.getAttribute('datetime') || timeEl.textContent.trim()) : '',
      });
    } catch(e) { /* skip */ }
  });
  return out;
})()
"""

# After opening a thread, scrape the last inbound bubble
THREAD_LAST_INBOUND_JS = r"""
(() => {
  // Get profile URL from the thread header link
  const profileLink = document.querySelector('a.msg-thread__link-to-profile, a[href*="/in/"]');
  const profile_url = profileLink ? (profileLink.href.startsWith('http') ? profileLink.href : ('https://www.linkedin.com' + profileLink.getAttribute('href'))) : '';

  // Inbound bubbles: NOT marked as "right-aligned" (which is the user's own messages)
  const bubbles = document.querySelectorAll('div.msg-s-event-listitem:not(.msg-s-event-listitem--right-aligned)');
  if (bubbles.length === 0) return { profile_url: profile_url.split('?')[0], last_inbound_text: '', last_inbound_ts: '' };
  const last = bubbles[bubbles.length - 1];
  const body = last.querySelector('p, span.msg-s-event-listitem__body, .msg-s-event-listitem__body');
  const timeEl = last.querySelector('time');
  return {
    profile_url: profile_url.split('?')[0],
    last_inbound_text: body ? body.textContent.trim().replace(/\s+/g, ' ') : '',
    last_inbound_ts: timeEl ? (timeEl.getAttribute('datetime') || timeEl.textContent.trim()) : '',
  };
})()
"""


def pull_recent_messages_cdp(limit: int = 30) -> list[dict]:
    """Pull recent conversation cards from LinkedIn messaging. Returns list of dicts."""
    state = _load_state()
    _check_captcha(state)

    tab = cdp_lite.new_tab("https://www.linkedin.com/messaging/")
    tab_id = tab["id"]
    results: list[dict] = []
    try:
        cdp_lite.wait_for(tab_id, "document.readyState === 'complete'", timeout=25)
        cdp_lite.sleep_human(2, 3)
        cdp_lite.wait_for(tab_id, "document.querySelectorAll('li.msg-conversation-listitem, li[class*=\"conversation-listitem\"]').length > 0", timeout=10)

        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"inbox_blocked: {blocked}")
            raise CaptchaCooldown(f"Inbox blocked: {blocked}")

        cards = cdp_lite.eval_in_tab(tab_id, INBOX_SCRAPE_JS, timeout=8) or []
        log.info(f"inbox: scraped {len(cards)} conversation cards")

        # For each card, navigate to its thread and pull the last inbound message
        for card in cards[:limit]:
            thread_url = card.get("thread_url")
            if not thread_url:
                continue
            cdp_lite.navigate(tab_id, thread_url, timeout=20)
            cdp_lite.sleep_human(1.5, 2)
            try:
                detail = cdp_lite.eval_in_tab(tab_id, THREAD_LAST_INBOUND_JS, timeout=6) or {}
            except Exception as e:
                log.warning(f"thread parse failed for {thread_url}: {e}")
                detail = {}
            record = {**card, **detail}
            record["ts_pulled"] = _now_iso()
            with INBOX_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            results.append(record)
        return results
    finally:
        cdp_lite.close_tab(tab_id)


# --- Pending invitations poll ------------------------------------------------
PENDING_INVITES_JS = r"""
(() => {
  const out = [];
  const cards = document.querySelectorAll('li.invitation-card, div.invitation-card, [data-view-name="invitation-card"], li[class*="invitation"]');
  cards.forEach(card => {
    try {
      const a = card.querySelector('a[href*="/in/"]');
      if (!a) return;
      const url = a.href.split('?')[0];
      out.push(url);
    } catch(e) { /* skip */ }
  });
  return out;
})()
"""


def pull_pending_invitations_cdp() -> dict:
    """Pull profile URLs that still have a pending invitation we sent."""
    state = _load_state()
    _check_captcha(state)

    tab = cdp_lite.new_tab("https://www.linkedin.com/mynetwork/invitation-manager/sent/")
    tab_id = tab["id"]
    try:
        cdp_lite.wait_for(tab_id, "document.readyState === 'complete'", timeout=25)
        cdp_lite.sleep_human(2, 3)

        blocked = _check_blocked(tab_id)
        if blocked:
            _trip_cooldown(state, f"invites_blocked: {blocked}")
            raise CaptchaCooldown(f"Pending invitations blocked: {blocked}")

        urls = cdp_lite.eval_in_tab(tab_id, PENDING_INVITES_JS, timeout=8) or []
        record = {"pending_profile_urls": urls, "raw_count": len(urls), "ts_pulled": _now_iso()}
        with ACCEPTS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        log.info(f"pending invitations: {len(urls)}")
        return record
    finally:
        cdp_lite.close_tab(tab_id)
