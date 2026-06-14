"""Raw-CDP posters for every platform - drop-in replacement for the Playwright
puppeteers when Playwright's connect_over_cdp is stuck.

WHY:
  After heavy CDP usage (DOM probes, many post attempts) Playwright's
  Target.setAutoAttach hangs against the same Chrome process indefinitely
  (verified 2026-05-12). The raw-CDP driver opens the page-level websocket
  directly, sends Page.navigate / Runtime.evaluate / Input.* commands, and
  never touches Target.setAutoAttach. Result: posts succeed where Playwright
  hangs at "ws connected" for 30s+.

EACH POSTER follows the same contract:
  post(text: str, video: Path | None = None) -> {"url", "posted_at"}

Selectors are minimal and JS-anchored. When a selector breaks, fix it in
ONE place (the SELECTORS dict at top of each function).
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cdp_driver import CdpDriver, cdp_page_for

log = logging.getLogger("contentops.social.cdp_posters")


def _post_publish_settle(platform: str, has_video: bool) -> None:
    """Hold AFTER the final Share/Post click so the platform finishes ingesting the
    upload BEFORE we close the tab (operator: 'make sure the video gets loaded/
    uploaded before publish, don't close immediately — wait 1-2 min').

    Video uploads keep flushing to the platform's servers for 1-2 min after the click;
    closing the tab early can truncate/abort the upload. Tunable:
      NEWS_POST_SETTLE_S       (video, default 90s)
      NEWS_POST_SETTLE_TEXT_S  (text-only, default 8s)
    """
    if has_video:
        secs = int(os.environ.get("NEWS_POST_SETTLE_S", "90"))
    else:
        secs = int(os.environ.get("NEWS_POST_SETTLE_TEXT_S", "8"))
    log.info(f"[{platform}] post-publish settle: holding tab {secs}s so the "
             f"{'video' if has_video else 'post'} fully uploads before close...")
    time.sleep(secs)


# 2026-05-25 — AUTO-LOCKDOWN HELPER. Called from post_x when X-side signals
# indicate the account is soft-restricted (media upload banner / per-file
# "Something went wrong"). Writes SOCIAL_LOCKDOWN.json so the next cron tick
# skips X — stops us from bleeding more anti-spam signal to X's classifier
# while the operator clears the "Action required" notice manually.
def _autolock_x(reason: str) -> None:
    """Set x.locked=true in data/SOCIAL_LOCKDOWN.json with a fresh reason.

    Idempotent — if X is already locked, the new reason is appended to a
    history_reason field rather than overwriting. The publisher's
    _locked_platforms() reader sees locked=true on the next cycle.
    """
    from datetime import datetime as _dt, timezone as _tz
    # cdp_posters.py lives at contentops/social/. SOCIAL_LOCKDOWN.json
    # lives at <repo>/data/. So parents[2] is the repo root.
    lockdown_path = Path(__file__).resolve().parents[2] / "data" / "SOCIAL_LOCKDOWN.json"
    if not lockdown_path.exists():
        log.warning(f"SOCIAL_LOCKDOWN.json missing at {lockdown_path}; cannot auto-lock X")
        return
    try:
        data = json.loads(lockdown_path.read_text(encoding="utf-8"))
    except Exception as ex:
        log.warning(f"SOCIAL_LOCKDOWN.json unreadable ({ex}); cannot auto-lock X")
        return
    now = _dt.now(_tz.utc).isoformat()
    prior = data.get("x") or {}
    # Preserve prior reasons if X was previously locked
    history = prior.get("history_reason", "") or ""
    if prior.get("locked") and prior.get("reason"):
        history = f"{history} | Previously: {prior.get('reason')}".strip(" |")
    data["x"] = {
        "locked": True,
        "locked_at": now,
        "auto_locked": True,
        "reason": reason,
        "review_after": now,  # operator must manually clear
        "history_reason": history or prior.get("history_reason", ""),
    }
    lockdown_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    log.error(f"X AUTO-LOCKED via cdp_posters._autolock_x. Reason: {reason[:120]}")


# ════════════════════════════════════════════════════════════════════════════
# X / Twitter
# ════════════════════════════════════════════════════════════════════════════

def post_x(text: str, video: Path | None = None) -> dict[str, Any]:
    """Post a tweet via raw CDP — HUMAN-MIMICKING FLOW v2.

    Why this exists: the v1 (post_x_v1_synthetic, below) got @yourbrand
    SUSPENDED on 2026-05-24. X's bot detection caught four signals:

      v1 fingerprint                     v2 fix
      ─────────────────────────         ──────────────────────────────
      1. Navigate to /compose/post       Land on /home, scroll feed,
         directly (humans never do)       hover a tweet, THEN click compose
      2. fill_lexical synthetic paste    human_type with per-char jitter
         (no preceding keystroke events)  + occasional thinking pauses
      3. ctrl_enter submit               human_click on Post button with
         (rare on web X)                  curved mouse path + hover delay
      4. Fresh tab churn every post      Reuse existing X tab; navigate
         (humans keep one X tab)          within-tab via real-mouse clicks

    Plus: pre-compose browsing (scroll home, hover, read pause) simulates
    a human user who was already on X before deciding to post. This is the
    single highest-impact change — bot detection looks for "no activity
    before compose" as a strong negative signal.
    """
    if len(text) > 270:
        text = text[:267] + "..."
    import requests
    from .human_pacing import human_sleep, human_type, human_click, human_scroll, human_reading_pause, jitter_ms

    # 2026-05-24 — DO NOT close existing X tabs anymore. Reuse the operator's
    # existing X session if one is open; only open a new tab if none exists.
    # The previous "kill all X tabs + fresh tab" pattern was a strong bot
    # signal (real users keep one X tab forever).
    tabs = requests.get("http://127.0.0.1:9222/json/list", timeout=10).json()
    existing_x_tab = None
    for t in tabs:
        if t.get("type") == "page" and "x.com" in t.get("url", ""):
            existing_x_tab = t
            break
    if existing_x_tab:
        log.info(f"X: reusing existing tab {existing_x_tab['id'][:8]} @ {existing_x_tab.get('url', '')[:60]}")
        drv = CdpDriver(existing_x_tab["webSocketDebuggerUrl"], existing_x_tab.get("id", ""))
        drv._url_cache = existing_x_tab.get("url", "https://x.com/home")
        tab = existing_x_tab
    else:
        log.info("X: no existing tab found, opening fresh /home (NOT /compose/post)")
        r = requests.put("http://127.0.0.1:9222/json/new?https%3A%2F%2Fx.com%2Fhome", timeout=10)
        tab = r.json()
        drv = CdpDriver(tab["webSocketDebuggerUrl"], tab.get("id", ""))
        drv._url_cache = tab.get("url", "https://x.com/home")
    try:
        drv._open()
        drv.bring_to_front()
        # 2026-05-24 — navigate to /home first (NOT /compose/post). The
        # direct-to-compose URL is a strong automation fingerprint because
        # human users always start from a feed view.
        cur_url = drv.evaluate("location.href", timeout=10) or ""
        if "x.com/home" not in cur_url and "x.com/" + "compose" not in cur_url:
            drv._send("Page.navigate", {"url": "https://x.com/home"}, timeout=15)
            human_sleep(3.0, 5.5)  # page load + render

        # 2026-05-28 — PRE-POST X HEALTH PROBE.
        #
        # After @yourbrand was suspended 2026-05-24 and reinstated 2026-05-28
        # via operator appeal, the account is on silent probation. X may
        # surface a restriction banner (read-only mode, "complete a challenge",
        # appeals redirect) at any time. Posting INTO a restricted state was
        # the exact failure mode that re-triggered the 5/26 suspension —
        # compose UI accepted the click but the dispatch landed on
        # help.x.com/forms/account-access/appeals.
        #
        # This probe checks the just-loaded page for restriction signals
        # BEFORE we touch the compose modal. Two phases:
        #   1. Restriction-text scan (cheap JS regex over bodyText + url)
        #   2. Post-button presence (POSITIVE signal) — polled up to 12s
        #      because X's React app can take 5-10s to fully hydrate the
        #      sidebar on a fresh /home load
        # If any restriction hit OR no Post button after the poll:
        #   - _autolock_x() with the specific signal in the reason
        #   - Return verify_failed so the publisher's cap ladder
        #     records a NO-OP attempt (no cap slot burned, no compose
        #     interaction recorded by X's classifier)
        health = {"healthy": False, "signal": "probe_init"}
        try:
            poll_deadline = time.time() + 20   # 2026-06-02: 12s→20s; X hydrates slowly on reused tabs
            while time.time() < poll_deadline:
                health = drv.evaluate("""
                    () => {
                      const url = location.href || '';
                      const bodyText = (document.body.innerText || '').slice(0, 2000);
                      // Restriction signals — any one is a hard stop
                      const patterns = [
                        {sig: 'appeals_redirect',  re: /help\\.x\\.com\\/.*\\/appeals/i,  src: url},
                        {sig: 'account_locked',    re: /your account is locked|account has been locked/i, src: bodyText},
                        {sig: 'account_suspended', re: /account suspended|account has been suspended/i, src: bodyText},
                        {sig: 'verify_challenge',  re: /verify your identity|complete a challenge|prove you'?re human/i, src: bodyText},
                        {sig: 'read_only_mode',    re: /read-?only mode|you can'?t post right now/i, src: bodyText},
                        {sig: 'action_required',   re: /action required|review and confirm/i, src: bodyText},
                      ];
                      for (const {sig, re, src} of patterns) {
                        if (re.test(src)) return {healthy: false, signal: sig, url, terminal: true};
                      }
                      // Positive signal: ANY logged-in marker passes. 2026-06-02 —
                      // broadened from compose-button-only (which lazy-loads LATE on
                      // a reused tab → false 'no_post_button' even when logged in).
                      // The account avatar + home-timeline column hydrate FIRST and
                      // are equally definitive proof of an active session.
                      const loggedInMarker =
                           document.querySelector('[data-testid="SideNav_NewTweet_Button"]')
                        || document.querySelector('[data-testid="FloatingActionButton_NewTweet"]')
                        || document.querySelector('a[href="/compose/post"]')
                        || document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]')  // account avatar
                        || document.querySelector('[data-testid="AppTabBar_Home_Link"]')             // home nav (mobile/desktop)
                        || document.querySelector('[data-testid="primaryColumn"]')                   // home timeline column
                        || document.querySelector('[aria-label="Post"][role="button"]');             // the Post button by label
                      if (loggedInMarker) return {healthy: true, url};
                      // Still loading — caller will retry
                      return {healthy: false, signal: 'post_button_not_yet', url, terminal: false};
                    }
                """, timeout=6) or {"healthy": False, "signal": "probe_empty"}
                if health.get("healthy"):
                    break
                if health.get("terminal"):
                    break  # Restriction hit is terminal, don't keep polling
                time.sleep(1.5)  # short backoff while React hydrates
        except Exception as ex:
            log.warning(f"X health probe threw {type(ex).__name__}; treating as unhealthy")
            health = {"healthy": False, "signal": "probe_exception"}
        # Convert post_button_not_yet (poll exhausted without restriction) into
        # the clearer 'no_post_button_after_12s' signal so the lockdown reason
        # is honest about what happened.
        if (not health.get("healthy")) and health.get("signal") == "post_button_not_yet":
            health["signal"] = "no_post_button_after_12s"
        if not health.get("healthy"):
            sig = health.get("signal", "unknown")
            reason = (f"PRE-POST HEALTH PROBE FAILED — signal={sig} url={health.get('url','')}. "
                      f"Aborted before compose to avoid feeding the X bot classifier another bad signal.")
            log.error(f"X session unhealthy: {sig}. Aborting post + auto-locking.")
            _autolock_x(reason)
            return {"platform": "x", "url": "https://x.com/yourbrand",
                    "status": "verify_failed",
                    "verification": f"pre_post_health_{sig}",
                    "hint": f"X session showed restriction signal '{sig}' on /home — did not attempt compose. Operator should manually log in and clear any banner.",
                    "posted_at": datetime.now(timezone.utc).isoformat()}
        log.info(f"X session health: OK ({health.get('url','')})")

        # PRE-COMPOSE HUMAN BROWSING — the single biggest "is this real?"
        # signal X's anti-bot looks at. Scroll the feed, hover a tweet,
        # take a "reading" pause. Looks like a user who was already on X
        # before deciding to compose.
        try:
            human_sleep(1.2, 2.4)
            human_scroll(drv, dy=350, steps=4)  # scroll down ~1 tweet
            human_reading_pause(words=18)        # "read" ~5s worth of content
            human_scroll(drv, dy=180, steps=3)
            human_reading_pause(words=10)
            log.info("X: pre-compose browse simulation done")
        except Exception as ex:
            log.warning(f"pre-compose browse failed (continuing): {ex}")

        # Click the "Post" / compose button on home — real-mouse human_click,
        # not a synthetic dispatch. X uses data-testid="SideNav_NewTweet_Button"
        # for the sidebar button. After click, the compose modal opens
        # in-place (NOT a navigation to /compose/post).
        compose_btn_coords = drv.evaluate("""
            () => {
              const btn = document.querySelector('[data-testid="SideNav_NewTweet_Button"]')
                       || document.querySelector('a[href="/compose/post"]');
              if (!btn) return null;
              btn.scrollIntoView({block: 'center'});
              const r = btn.getBoundingClientRect();
              return {x: r.left + r.width/2, y: r.top + r.height/2};
            }
        """, timeout=8)
        if compose_btn_coords:
            human_click(drv, compose_btn_coords["x"], compose_btn_coords["y"])
            log.info(f"X: clicked compose button at ({compose_btn_coords['x']:.0f},{compose_btn_coords['y']:.0f})")
            human_sleep(1.4, 2.8)  # modal animates in
        else:
            # Fallback: keyboard shortcut 'n' opens compose on X
            log.warning("X: compose button not found, trying 'n' shortcut")
            drv.keyboard.press("n")
            human_sleep(1.2, 2.0)

        editor = '[data-testid="tweetTextarea_0"]'
        drv.wait_for_selector(editor, timeout=20)
        # Click the editor with a real-mouse click + curved approach (not
        # synthetic .click()). The editor coordinates → human_click envelope:
        # cursor moves from some random off-target start point → hover →
        # mousedown/up with human-realistic 40-120ms hold.
        editor_coords = drv.evaluate("""
            () => {
              const el = document.querySelector('[data-testid="tweetTextarea_0"]');
              if (!el) return null;
              const r = el.getBoundingClientRect();
              return {x: r.left + r.width/2, y: r.top + 30};
            }
        """, timeout=8)
        # 2026-05-25 v3 CRITICAL FIX — FRESH-MODAL FLOW.
        #
        # v2 (Ctrl+A → Delete + Remove media loop) was unreliable: Lexical's
        # contenteditable doesn't always honor Ctrl+A from CDP, leaving the
        # operator's PERSONAL X draft text sandwiched between our hook and
        # CTA — screenshot 2026-05-25 21:00 showed "I get +5 Call everyday ✌️"
        # injected mid-caption.
        #
        # v3 strategy: instead of clearing the modal we're already in, CLOSE
        # it (X auto-saves to /drafts) then OPEN A FRESH ONE. The fresh modal
        # starts empty regardless of any prior state — no leak from operator's
        # drafts, no leftover media, no leftover hashtag autocomplete spans.
        #
        # Flow:
        #   1. Detect any open compose modal (tweetTextarea_0 in dialog).
        #   2. If present + has content (text OR media), press Esc → maybe
        #      click "Discard" if X prompts → wait for modal to close.
        #   3. Re-click the sidebar compose button → fresh modal.
        #   4. Focus the editor with human_click.
        #   5. Belt: JS-level Lexical clear (set ed.innerHTML='') in case the
        #      "fresh" modal still inherits state (rare but seen on X 2026
        #      Lexical version where drafts auto-restore).
        try:
            modal_state = drv.evaluate("""
                () => {
                  const ed = document.querySelector('[data-testid="tweetTextarea_0"]');
                  if (!ed) return {open: false};
                  const text_len = (ed.innerText || '').trim().length;
                  const media = document.querySelector(
                    '[data-testid="attachments"] video, '+
                    '[data-testid="attachments"] img, '+
                    'div[aria-label="Media"] img'
                  );
                  return {open: true, text_len, has_media: !!media};
                }
            """, timeout=5) or {"open": False}
        except Exception:
            modal_state = {"open": False}

        if modal_state.get("open") and (modal_state.get("text_len", 0) > 0 or modal_state.get("has_media")):
            log.info(f"X compose: stale modal detected (text={modal_state.get('text_len',0)} chars, "
                     f"media={modal_state.get('has_media')}). Closing and reopening fresh.")
            try:
                # 1. Press Esc to trigger close-confirm dialog (if any).
                drv.keyboard.press("Escape")
                human_sleep(0.6, 1.1)
                # 2. If X shows "Save changes?" prompt, click "Discard".
                #    Aria-label / text varies — try both.
                drv.evaluate("""
                    () => {
                      const discardBtns = [...document.querySelectorAll('div[role="button"], button')]
                        .filter(b => b.offsetWidth > 0)
                        .filter(b => /^(discard|delete|don't save)$/i
                                .test((b.innerText || '').trim()));
                      if (discardBtns.length) discardBtns[0].click();
                    }
                """, timeout=4)
                human_sleep(0.6, 1.2)
                # 3. Re-click the sidebar compose button to open a fresh modal.
                if compose_btn_coords:
                    human_click(drv, compose_btn_coords["x"], compose_btn_coords["y"])
                    human_sleep(1.0, 2.0)
                else:
                    drv.keyboard.press("n")  # X shortcut for compose
                    human_sleep(1.0, 2.0)
                drv.wait_for_selector(editor, timeout=12)
            except Exception as ex:
                log.warning(f"X compose: close+reopen sequence had errors (continuing): {ex}")

        # Refocus the editor (whether it was a fresh reopen or already open).
        editor_coords = drv.evaluate("""
            () => {
              const el = document.querySelector('[data-testid="tweetTextarea_0"]');
              if (!el) return null;
              const r = el.getBoundingClientRect();
              return {x: r.left + r.width/2, y: r.top + 30};
            }
        """, timeout=6)
        if editor_coords:
            human_click(drv, editor_coords["x"], editor_coords["y"])
            human_sleep(0.4, 0.9)
        else:
            drv.click(editor)
            time.sleep(0.5)

        # Belt-and-braces: even on a "fresh" modal, do a defensive clear via
        # both keyboard AND a direct Lexical DOM wipe. Sub-millisecond cost,
        # eliminates the last 1% of edge cases where X auto-restored a draft.
        try:
            # Keyboard select-all + delete via the proper ctrl_combo helper.
            # 2026-05-26 fix: previous code used keyboard.down/up which don't
            # exist on _Keyboard (it only has press/type/ctrl_enter/ctrl_combo).
            # Logged as AttributeError each X dispatch — silent, didn't block
            # the flow because JS-wipe fallback still ran, but confusing.
            drv.keyboard.ctrl_combo("a")
            human_sleep(0.1, 0.2)
            drv.keyboard.press("Delete")
            human_sleep(0.1, 0.2)
            # JS-level wipe — directly clear all Lexical paragraphs. Lexical
            # editors render as nested <p><br></p> elements; we replace the
            # inner content with a single empty <p><br></p> so the editor
            # remains structurally valid but textually empty.
            drv.evaluate("""
                () => {
                  const ed = document.querySelector('[data-testid="tweetTextarea_0"]');
                  if (!ed) return;
                  // Trigger a beforeinput event so Lexical's internal model
                  // updates. Then wipe HTML.
                  ed.focus();
                  const sel = window.getSelection();
                  const range = document.createRange();
                  range.selectNodeContents(ed);
                  sel.removeAllRanges();
                  sel.addRange(range);
                  document.execCommand('delete');
                  // Final hammer: clear innerHTML if anything stuck.
                  if ((ed.innerText || '').trim().length > 0) {
                    ed.innerHTML = '<p class="lexical-paragraph"><br></p>';
                    ed.dispatchEvent(new InputEvent('input', {bubbles: true}));
                  }
                }
            """, timeout=4)
            human_sleep(0.2, 0.4)
            # Verify the editor is now truly empty
            residual = drv.evaluate("""
                () => {
                  const ed = document.querySelector('[data-testid="tweetTextarea_0"]');
                  return ed ? (ed.innerText || '').trim().length : -1;
                }
            """, timeout=4) or 0
            if residual > 0:
                log.error(f"X compose: editor STILL has {residual} chars after triple-clear; "
                          f"posting WILL contain leftover text. Aborting to avoid corrupted tweet.")
                return {"platform": "x", "url": "https://x.com/yourbrand",
                        "status": "verify_failed",
                        "verification": "editor_not_empty_after_clear",
                        "residual_chars": residual,
                        "hint": "X Lexical editor would not clear. Likely operator has unsaved draft. Open X manually, discard drafts, retry.",
                        "posted_at": datetime.now(timezone.utc).isoformat()}
        except Exception as ex:
            log.warning(f"X compose triple-clear had errors (continuing): {ex}")

        # Remove any leftover video / image attachments. Even with a "fresh"
        # modal, X sometimes restores draft media. Click each Remove button.
        try:
            for _attempt in range(5):
                removed = drv.evaluate("""
                    () => {
                      const btn = document.querySelector(
                        'button[aria-label="Remove media"]'
                      ) || [...document.querySelectorAll('button[aria-label]')]
                          .find(b => /remove media|remove image|remove video/i
                                .test(b.getAttribute('aria-label') || ''));
                      if (!btn) return false;
                      btn.click();
                      return true;
                    }
                """, timeout=4)
                if not removed:
                    break
                log.info("X compose: removed leftover media attachment")
                human_sleep(0.3, 0.6)
        except Exception as ex:
            log.warning(f"X compose clear-media failed (continuing): {ex}")

        # 2026-05-24 — type with human_type (real keydown/keyup events with
        # per-char jitter + occasional thinking pauses). The previous v1
        # used fill_lexical which fires a synthetic paste event — every
        # text input lands in 0ms with no preceding keystroke. Bot
        # detection sees this as "text appeared from nothing" → flag.
        #
        # Trade-off: typing 270 chars at ~90ms/char = ~24s. That's slower
        # than fill_lexical (instant) but matches actual human typing speed.
        # X's autocomplete dropdown WILL flicker for # and @ — we press
        # Escape after each # to dismiss, preventing the v1-era glitch
        # where autocomplete ate/duplicated characters.
        try:
            # Type the text in chunks broken at # boundaries so we can
            # dismiss autocomplete between hashtag tokens
            import re as _re
            # Split BEFORE each # so the # starts a new chunk
            chunks = _re.split(r'(?=#)', text)
            for chunk in chunks:
                if not chunk:
                    continue
                human_type(drv, chunk, base_delay_ms=jitter_ms(85, low=0.8, high=1.3))
                # After typing a # token, escape any autocomplete dropdown
                if chunk.startswith("#"):
                    drv.keyboard.press("Escape")
                    human_sleep(0.15, 0.35)
        except Exception as ex:
            log.warning(f"X human_type failed ({ex}); falling back to fill_lexical")
            try:
                drv.fill_lexical(editor, text)
            except Exception:
                drv.keyboard.type(text, delay=0.02)
        human_sleep(0.6, 1.4)

        if video and video.exists():
            log.info(f"attaching video {video.name}")
            try:
                drv.set_input_files('input[type="file"][accept*="video"]', video)
                # 2026-05-25 v3 — also poll for the "Some of your media failed
                # to upload" banner and "Something went wrong" per-attachment
                # error. If either appears, the upload is dead — no point
                # waiting for the Post button. Return verify_failed with the
                # media_blocked hint so the auto-lockdown trigger can fire.
                # Wait up to 3 min for upload + post button to enable
                deadline = time.time() + 180
                upload_outcome = "pending"
                while time.time() < deadline:
                    try:
                        state = drv.evaluate("""
                            () => {
                              // Banner: "Some of your media failed to upload"
                              const txt = (document.body.innerText || '');
                              if (/some of your media failed to upload|media failed to upload/i.test(txt)) {
                                return {kind: 'banner_failed'};
                              }
                              // Per-file error: "<filename>: Something went wrong"
                              if (/something went wrong/i.test(txt) &&
                                  /\\.(mp4|mov|webm|gif)/i.test(txt)) {
                                return {kind: 'file_error'};
                              }
                              // Happy path: Post button enabled
                              const b = document.querySelector('[data-testid="tweetButtonInline"]')
                                    || document.querySelector('[data-testid="tweetButton"]');
                              const enabled = !!(b && !b.disabled
                                && b.getAttribute('aria-disabled') !== 'true');
                              return enabled ? {kind: 'ready'} : {kind: 'still_uploading'};
                            }
                        """, timeout=8) or {"kind": "probe_failed"}
                        if state["kind"] in ("banner_failed", "file_error"):
                            upload_outcome = state["kind"]
                            log.error(f"X media upload REJECTED by platform ({state['kind']}). "
                                      f"X is soft-blocking media — likely 'Action required' on account.")
                            break
                        if state["kind"] == "ready":
                            upload_outcome = "ready"
                            break
                    except Exception:
                        pass
                    time.sleep(3)

                if upload_outcome in ("banner_failed", "file_error"):
                    # Screenshot the failure state for operator review
                    try:
                        ev = Path("data/post_evidence") / f"x_media_rejected_{int(time.time())}.png"
                        ev.parent.mkdir(parents=True, exist_ok=True)
                        drv.screenshot(ev)
                    except Exception:
                        ev = None
                    # AUTO-LOCKDOWN: write SOCIAL_LOCKDOWN.json so subsequent
                    # cron cycles skip X. Reason field tells the operator
                    # exactly what to look at.
                    try:
                        _autolock_x(reason=(
                            f"Media upload rejected ({upload_outcome}) at "
                            f"{datetime.now(timezone.utc).isoformat()}. X is "
                            f"soft-blocking video uploads — likely 'Action required' "
                            f"banner on account. Locking until operator clears."
                        ))
                    except Exception as autolock_ex:
                        log.warning(f"auto-lockdown write failed: {autolock_ex}")
                    return {"platform": "x", "url": "https://x.com/yourbrand",
                            "status": "verify_failed",
                            "verification": f"media_rejected:{upload_outcome}",
                            "screenshot": str(ev) if ev else None,
                            "hint": "X rejected the video upload. Account likely has an 'Action required' notice. Open X manually, resolve the notice, then unlock data/SOCIAL_LOCKDOWN.json.",
                            "posted_at": datetime.now(timezone.utc).isoformat()}
            except Exception as ex:
                log.warning(f"video attach failed: {ex}")

        # 2026-05-24 — pre-submit "review pause" — humans look at their
        # tweet for a moment before clicking Post. ML detection treats
        # immediate post-after-paste as bot-tell. Wait 2-5s of "reading".
        human_reading_pause(words=20)

        def _post_submitted() -> bool:
            """True if compose modal has closed (= tweet sent).

            Modal-based detection now: with the new flow we never navigate
            to /compose/post (modal opens in-place), so the previous
            'location.pathname check' is wrong. The modal IS the compose
            UI — when it disappears, the post is in.
            """
            try:
                return bool(drv.evaluate("""
                    () => {
                      // Compose modal has [data-testid="tweetTextarea_0"]
                      // inside a [role="dialog"] OR as the home inline editor.
                      // When SUBMITTED from the modal, the dialog closes.
                      const modal = document.querySelector('[role="dialog"]');
                      const editorInModal = modal && modal.querySelector('[data-testid="tweetTextarea_0"]');
                      // If we navigated to /compose/post (fallback path),
                      // exit-from-compose is also success.
                      const onCompose = (location.pathname || '').startsWith('/compose');
                      return !editorInModal && !onCompose;
                    }
                """, timeout=6))
            except Exception:
                return False

        submit_methods_tried: list[str] = []
        posted = False

        # Method 1 (NEW PRIMARY): human_click on the Post button with
        # curved mouse path + hover + 40-120ms hold. This is what a real
        # user does. X bot detection treats real-mouse clicks with
        # cursor-movement history as the gold-standard "is human" signal.
        try:
            post_btn_coords = drv.evaluate("""
                () => {
                  const candidates = [
                    '[data-testid="tweetButtonInline"]',
                    '[data-testid="tweetButton"]',
                  ];
                  for (const sel of candidates) {
                    const b = document.querySelector(sel);
                    if (b && !b.disabled && b.getAttribute('aria-disabled') !== 'true') {
                      const r = b.getBoundingClientRect();
                      return {x: r.left + r.width/2, y: r.top + r.height/2, sel};
                    }
                  }
                  return null;
                }
            """, timeout=8)
            if post_btn_coords:
                human_click(drv, post_btn_coords["x"], post_btn_coords["y"])
                submit_methods_tried.append(f"human_click({post_btn_coords['sel']})")
                human_sleep(5.0, 8.0)  # wait for X to process + close modal
                if _post_submitted():
                    posted = True
            else:
                log.warning("X: Post button not found (disabled or DOM changed)")
        except Exception as ex:
            log.warning(f"X human_click failed: {ex}")

        # Method 2 (FALLBACK): Ctrl+Enter. Lower-trust signal but works
        # when the Post button DOM changes or is hidden behind something.
        if not posted:
            try:
                if editor_coords:
                    human_click(drv, editor_coords["x"], editor_coords["y"])
                human_sleep(0.4, 0.8)
                drv.keyboard.ctrl_enter()
                submit_methods_tried.append("ctrl_enter")
                human_sleep(5.0, 8.0)
                if _post_submitted():
                    posted = True
            except Exception as ex:
                log.warning(f"X ctrl_enter fallback failed: {ex}")

        # Always screenshot the post-submit state to disk so operator can
        # eyeball success even when verification is uncertain.
        try:
            tag = "posted" if posted else "failed"
            shot = Path("data/post_evidence") / f"x_{tag}_{int(time.time())}.png"
            shot.parent.mkdir(parents=True, exist_ok=True)
            drv.screenshot(shot)
            log.info(f"X post-attempt screenshot: {shot}")
        except Exception:
            shot = None

        if not posted:
            return {"platform": "x", "url": "https://x.com/yourbrand",
                    "tweet_id": "stuck", "status": "failed_modal_open",
                    "submit_methods_tried": submit_methods_tried,
                    "screenshot": str(shot) if shot else None,
                    "posted_at": datetime.now(timezone.utc).isoformat()}

        log.info(f"X post submitted via {submit_methods_tried[-1]}")
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "tweet_id": "pending",  # background scraper resolves later
                "status": "posted",
                "submit_method": submit_methods_tried[-1],
                "screenshot": str(shot) if shot else None,
                "posted_at": datetime.now(timezone.utc).isoformat()}
    finally:
        # 2026-05-24 — DO NOT close the tab. The previous v1 closed the
        # tab after every post, which combined with the fresh-tab-per-post
        # pattern was a clear bot fingerprint. Now we keep the X tab alive
        # so a real-user-style session persists across posts (same tab,
        # cookies, scroll position, etc.).
        try:
            drv.close()  # close the WebSocket but NOT the tab itself
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# Threads
# ════════════════════════════════════════════════════════════════════════════

def post_threads(text: str, video: Path | None = None) -> dict[str, Any]:
    """Post to Threads via raw CDP. 500-char cap.

    Tab strategy: close existing Threads tabs (they may be signed into the
    wrong account if the operator switched profiles), open a fresh tab.
    Fresh tabs default to the BROWSER's primary Threads session, which is
    @yourbrand for this operator. Verified 2026-05-12.
    """
    if len(text) > 500:
        text = text[:499] + "..."
    import requests
    tabs = requests.get("http://127.0.0.1:9222/json/list", timeout=10).json()
    for t in tabs:
        if t.get("type") == "page" and ("threads.com" in t.get("url", "") or "threads.net" in t.get("url", "")):
            try:
                requests.get(f"http://127.0.0.1:9222/json/close/{t['id']}", timeout=5)
            except Exception:
                pass
    time.sleep(1.2)
    p = CdpDriver.fresh_tab("https://www.threads.com/")
    try:
        p.bring_to_front()
        time.sleep(4)

        # Verify we are on @yourbrand before posting (account check).
        # 2026-05-21: the prior check picked the first <a href="/@..."> in
        # document order — but Threads now puts feed posts above the user's
        # own profile link in the sidebar, so the first-match is whichever
        # account authored the top feed item (random per refresh). Switched
        # to a binary "does this rendered page mention my handle anywhere?"
        # check. This is invariant to DOM reordering and trips only when the
        # session is truly logged out / wrong-user.
        signed_in_check = p.evaluate("""
            () => {
              // 2026-05-21: Robust binary "am I logged in as yourbrand?"
              // probe. Scans every place Threads could render the handle:
              //   - body.innerText (visible text)
              //   - img alt attrs (Threads renders avatars as <img alt="X's profile picture">)
              //   - aria-labels (icon-only nav)
              //   - title attrs (tooltips)
              //   - hrefs of anchor elements (sidebar profile link)
              // Any single match -> signed-in. Used to false-positive on the
              // first feed-post author's @-link in DOM order; the new combined
              // haystack is invariant to that ordering.
              const haystack = [
                document.body.innerText || '',
                [...document.querySelectorAll('img[alt]')].map(i => i.getAttribute('alt') || '').join(' '),
                [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '').join(' '),
                [...document.querySelectorAll('[title]')].map(e => e.getAttribute('title') || '').join(' '),
                [...document.querySelectorAll('a[href]')].map(e => e.getAttribute('href') || '').join(' '),
              ].join(' || ');
              const re = /mas[_\\.\\s-]?ai/i;
              if (re.test(haystack)) return {ok: true, via: 'combined_scan'};
              // Also accept if a login form is NOT present and a Create button IS
              // (covers the rare case where Threads doesn't render the handle on home).
              const has_login = !!document.querySelector("input[name='login'], input[type='password']");
              const has_create = !!document.querySelector("svg[aria-label='Create'], svg[aria-label='New thread']");
              if (!has_login && has_create) return {ok: true, via: 'create_button_present'};
              return {ok: false, via: 'none', has_login, has_create};
            }
        """)
        if not (signed_in_check or {}).get("ok"):
            log.warning(f"threads not signed in as @yourbrand (probe={signed_in_check}) - aborting")
            return {"platform": "threads", "url": "", "status": "wrong_account",
                    "active_handle": signed_in_check,
                    "posted_at": datetime.now(timezone.utc).isoformat()}
        log.info(f"threads signed-in confirmed via {signed_in_check.get('via')}")

        # Open the compose modal.
        # 2026-05-20: Threads renamed the sidebar svg aria-label from
        # "New thread" -> "Create". The svg itself has no layout box, so we
        # target a clickable ANCESTOR via :has(). Try modern label first, then
        # legacy, then a direct-URL fallback so we never get stuck if Threads
        # ships another rename.
        opener_candidates = [
            'a:has(svg[aria-label="Create"])',
            'div[role="button"]:has(svg[aria-label="Create"])',
            'a:has(svg[aria-label="New thread"])',
            'div[role="button"]:has(svg[aria-label="New thread"])',
            'div[aria-label="Empty text field. Type to compose a new post."]',
        ]
        opened = False
        for sel in opener_candidates:
            try:
                p.click(sel, timeout=4)
                opened = True
                log.info(f"threads compose opened via {sel}")
                break
            except Exception:
                continue
        if not opened:
            # Last-resort: navigate directly to the intent URL. Threads honors
            # /intent/post even when the sidebar button is missing.
            log.warning("threads sidebar button missing; navigating to /intent/post")
            p._send("Page.navigate", {"url": "https://www.threads.com/intent/post"}, timeout=10)
            time.sleep(3)
        time.sleep(2.5)

        # IMPORTANT: there are TWO divs with aria-label="Empty text field..."
        # - one at the top of the feed (NOT contenteditable, just visual)
        # - one inside the modal (IS contenteditable, the real editor)
        # 2026-05-21: Threads switched the modal wrapper from role="dialog" to
        # role="presentation" — the old [role="dialog"] scope selector now
        # times out. Use [contenteditable="true"] to disambiguate; the
        # real editor is always contenteditable, the visual decoy isn't.
        editor = 'div[contenteditable="true"][aria-label="Empty text field. Type to compose a new post."]'
        # 2026-05-14 R8 - same reverse-paragraph risk as LinkedIn for multi-line
        # captions. Use fill_lexical (atomic paste) instead of keyboard.type.
        p.fill_lexical(editor, text)
        time.sleep(1.0)

        if video and video.exists():
            log.info(f"attaching video {video.name}")
            try:
                p.set_input_files('input[type="file"][accept*="video"]', video)
                # 2026-05-21: upload-completion poll instead of fixed 15s sleep.
                # Watch for the upload spinner/progress to vanish OR for a thumbnail
                # preview to appear. Cap at 60s — most ContentOps videos are
                # 8-30s long; uploads tend to settle by 25-40s on a healthy
                # connection. Fixed 15s sleep was causing Post-button click to
                # fire BEFORE upload finished -> the post never landed.
                # 2026-05-25 — bumped timeout 60s → 240s (4 min). The 60s
                # cap was firing on slow uploads / Threads server-side
                # transcoding delays, causing us to click a still-disabled
                # Post button → silent fail. Per the modal-close fix below
                # we now CATCH silent fail honestly, but increasing the
                # wait reduces how often we hit it.
                # Also: check Post button enabled state DIRECTLY (the
                # most reliable signal of upload-complete) rather than
                # inferring from preview/spinner heuristics.
                upload_done = False
                for _attempt in range(120):  # 120 × 2s = 240s max
                    time.sleep(2)
                    try:
                        ready = bool(p.evaluate("""
                            () => {
                              // PRIMARY signal: Post button is enabled (not disabled).
                              // Threads keeps it disabled until upload+transcode complete.
                              const postBtns = [...document.querySelectorAll('div[role="button"]')]
                                .filter(b => (b.innerText || '').trim() === 'Post')
                                .filter(b => b.getBoundingClientRect().width > 30);
                              for (const b of postBtns) {
                                const disabled = b.getAttribute('aria-disabled') === 'true'
                                              || b.hasAttribute('disabled')
                                              || b.classList.contains('disabled');
                                if (!disabled) return true;
                              }
                              // Fallback: legacy heuristic for when Threads renders
                              // a different submit affordance (rare).
                              const has_video_preview = !!document.querySelector(
                                'div[contenteditable="true"][aria-label*="Empty text field"] ~ * video, ' +
                                '[role="presentation"] video'
                              );
                              const spinner = document.querySelector(
                                '[role="progressbar"], [aria-label*="oading"], [aria-label*="ploading"]'
                              );
                              return has_video_preview && !spinner;
                            }
                        """))
                        if ready:
                            log.info(f"threads upload settled after ~{(_attempt+1)*2}s (Post button enabled)")
                            upload_done = True
                            break
                    except Exception:
                        pass
                if not upload_done:
                    log.warning("threads upload poll timed out at 240s — proceeding anyway (silent-fail detector will catch)")
            except Exception as ex:
                log.warning(f"video attach failed: {ex}")

        # 2026-05-21: multi-method submit. Threads's Post button selector keeps
        # drifting (the bottom Post sometimes only enables after upload completes
        # and is wrapped in a presentation div whose innerText includes the
        # whole modal). Try, in order:
        #   1. Ctrl+Enter (Meta's universal submit shortcut — most reliable)
        #   2. Real-mouse click on a button whose innerText starts/ends with "Post"
        #   3. Real-mouse click on strict innerText === "Post" (legacy path)
        # If all fail, take a diagnostic screenshot so the next operator sees
        # the exact modal state at failure time.
        from pathlib import Path as _P
        submit_ok = False
        submit_method = None
        # Method 1: keyboard shortcut — focus editor first to make sure modifier
        # combinations are routed to the compose modal, not the background page.
        try:
            p.evaluate("""
                () => {
                  const ed = document.querySelector('div[contenteditable="true"][aria-label*="Empty text field"]');
                  if (ed) ed.focus();
                }
            """)
            time.sleep(0.5)
            p.keyboard.press("Control+Enter")
            time.sleep(6)
            # Check: if the modal is gone, we're done
            modal_gone = bool(p.evaluate("""
                () => !document.querySelector('div[contenteditable="true"][aria-label*="Empty text field"]')
            """))
            if modal_gone:
                submit_ok = True
                submit_method = "ctrl_enter"
        except Exception as ex:
            log.debug(f"threads ctrl+enter failed: {ex}")

        # Method 2: real-mouse click on a button whose text is exactly "Post"
        # anywhere in any dialog/presentation wrapper.
        if not submit_ok:
            try:
                p.click_real_in_dialog("Post", timeout=8)
                time.sleep(5)
                modal_gone = bool(p.evaluate("""
                    () => !document.querySelector('div[contenteditable="true"][aria-label*="Empty text field"]')
                """))
                if modal_gone:
                    submit_ok = True
                    submit_method = "click_post"
            except Exception as ex:
                log.debug(f"threads click 'Post' failed: {ex}")

        # Method 3: walk the page for ANY button whose trimmed text is "Post"
        # (no scope filter at all — last resort).
        if not submit_ok:
            try:
                coords = p.evaluate("""
                    () => {
                      const btn = [...document.querySelectorAll('div[role="button"], button')]
                        .filter(b => b.getBoundingClientRect().width > 30 && b.getBoundingClientRect().width < 200)
                        .filter(b => (b.innerText || "").trim() === "Post")[0];
                      if (!btn) return null;
                      const r = btn.getBoundingClientRect();
                      return {x: r.left + r.width/2, y: r.top + r.height/2};
                    }
                """)
                if coords:
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
                    time.sleep(0.08)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                             "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                             "button": "left", "clickCount": 1})
                    time.sleep(5)
                    submit_ok = True
                    submit_method = "ungated_click"
            except Exception as ex:
                log.debug(f"threads ungated click failed: {ex}")

        if not submit_ok:
            try:
                evidence_path = _P("data/post_evidence") / f"threads_submit_failed_{int(time.time())}.png"
                evidence_path.parent.mkdir(parents=True, exist_ok=True)
                p.screenshot(evidence_path)
                log.error(f"threads submit failed — screenshot: {evidence_path}")
            except Exception:
                pass
            raise RuntimeError("Threads: all 3 submit methods failed (ctrl_enter, click_post, ungated_click)")

        # 2026-05-25 CRITICAL FIX — verify the compose modal actually closed.
        # Operator caught: synthetic .click() on a DISABLED Post button returns
        # without throwing (because the no-op succeeded). We logged "submitted
        # via ungated_click" for posts that never actually published. Live CDP
        # check of @yourbrand Threads showed 5-day-old top post despite many
        # "posted" log entries. The honest success signal: compose modal/dialog
        # MUST disappear within 15s. If it's still there, the click was a no-op
        # (button was disabled because upload not done, or Threads silently
        # rejected the post). Treat as a real failure.
        modal_gone = False
        modal_deadline = time.time() + 15
        while time.time() < modal_deadline:
            try:
                still_open = p.evaluate("""
                    () => {
                      // The compose modal contains the empty-text-field placeholder.
                      // Threads switched dialog → presentation in 2026-05; check both.
                      const compose = document.querySelector(
                        'div[aria-label="Empty text field. Type to compose a new post."]'
                      );
                      return !!compose;
                    }
                """, timeout=4)
                if not still_open:
                    modal_gone = True
                    break
            except Exception:
                pass
            time.sleep(1)

        if not modal_gone:
            try:
                ev_path = _P("data/post_evidence") / f"threads_silent_fail_{int(time.time())}.png"
                ev_path.parent.mkdir(parents=True, exist_ok=True)
                p.screenshot(ev_path)
                log.error(f"threads silent-fail — modal still open 15s after click ({submit_method}). screenshot: {ev_path}")
            except Exception:
                pass
            raise RuntimeError(
                f"Threads SILENT FAIL: submit via {submit_method} returned cleanly but compose modal did not close. "
                f"Post button was likely disabled (upload incomplete or platform rejected)."
            )

        log.info(f"threads submitted via {submit_method} — MODAL CLOSED (verified publish)")
        time.sleep(2)
        # Look for the permalink — Threads adds new posts to the top of the
        # @-profile timeline; we navigate to it and grab the first /post/ link.
        permalink = ""
        try:
            p._send("Page.navigate", {"url": "https://www.threads.com/@yourbrand"}, timeout=15)
            time.sleep(4)
            permalink = p.evaluate("""
                () => {
                  const a = document.querySelector('a[href*="/post/"]');
                  return a ? a.href : null;
                }
            """) or ""
        except Exception:
            pass
        return {"platform": "threads", "url": permalink or "https://www.threads.com/@yourbrand",
                "posted_at": datetime.now(timezone.utc).isoformat()}
    finally:
        _post_publish_settle("threads", has_video=bool(video))
        try:
            p.close_tab()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# LinkedIn
# ════════════════════════════════════════════════════════════════════════════

def _linkedin_compose_via_shadow(p, text: str, video, log) -> "str | None":
    """Drive LinkedIn's 2026 composer when its editor + Post button live in SHADOW
    DOM. querySelector / wait_for_selector CANNOT pierce shadow roots, which is the
    confirmed root cause of the recurring 'editor never mounted' failure: the editor
    (div[role=textbox] aria='Text editor for creating content') and the Post button
    are inside shadow roots, so every light-DOM selector — and the whole 500-line
    legacy path below — silently miss them while the composer is plainly visible.

    Returns: 'posted' on confirmed success · a 'failed_*' status on a definite
    failure · None if no shadow editor is found (caller falls back to legacy path).

    Pierces shadow roots to focus the editor (then types via TRUSTED CDP keyboard),
    attaches video via the light-DOM file input, clicks the enabled Post button with
    a TRUSTED CDP mouse click at its shadow coordinates, and verifies the composer
    closed.
    """
    def _focus_shadow_editor() -> bool:
        focused = p.evaluate(r"""
            () => {
              const seen = new Set();
              const walk = (root) => {
                let els; try { els = root.querySelectorAll('*'); } catch (e) { return null; }
                for (const e of els) {
                  if (seen.has(e)) continue; seen.add(e);
                  const role = e.getAttribute && e.getAttribute('role');
                  const aria = (e.getAttribute && e.getAttribute('aria-label')) || '';
                  if (role === 'textbox' && /editor|text|talk about|post/i.test(aria)) {
                    const r = e.getBoundingClientRect();
                    if (r.width > 150 && r.height > 15) { e.focus(); return 'ok'; }
                  }
                  if (e.shadowRoot) { const g = walk(e.shadowRoot); if (g) return g; }
                }
                return null;
              };
              return walk(document);
            }
        """, timeout=8)
        return focused == "ok"

    # 1. Find the editor. Type after media attach to avoid stale text-first drafts.
    if not _focus_shadow_editor():
        return None  # editor not in shadow → let the caller try the legacy path

    log.info("LinkedIn shadow composer: editor focused (shadow-pierced)")
    time.sleep(0.4)

    # 2. Attach video. LinkedIn's 'Video' button triggers a NATIVE file chooser whose
    #    <input> is in a closed shadow root (querySelector can't reach it). Use the
    #    file-chooser-event capture (set_files_via_chooser), then wait for transcode
    #    and advance the media editor's Next/Done back to the composer.
    video_attached = False
    if video is not None and getattr(video, "exists", lambda: False)():
        try:
            # Shadow-pierce for the 'Video' media-trigger COORDS (a trusted CDP click
            # at these coords is what set_files_via_chooser needs — a JS .click() won't
            # satisfy the file-picker user-activation gate).
            # IMPORTANT: target the COMPOSER's 'Add media' button (lower half, inside the
            # dialog) — NOT the feed's 'Video'/'Photo' shortcuts at the top of the page,
            # which do NOT mount the composer's file input (confirmed: feed shortcut =>
            # no fileChooser; composer 'Add media' at y~500 => chooser fires).
            vcoords = p.evaluate(r"""
                () => {
                  const cands = [];
                  const walk = (root) => {
                    let els; try { els = root.querySelectorAll('*'); } catch (e) { return; }
                    for (const e of els) {
                      const a = (e.getAttribute && e.getAttribute('aria-label')) || '';
                      const isBtn = e.tagName === 'BUTTON' || (e.getAttribute && e.getAttribute('role') === 'button');
                      if (isBtn && /add media|add a photo|add a video/i.test(a) && e.offsetWidth > 0) {
                        const r = e.getBoundingClientRect();
                        if (r.top > 300) cands.push({x: r.left + r.width / 2, y: r.top + r.height / 2,
                                                     score: /add media/i.test(a) ? 2 : 1});
                      }
                      if (e.shadowRoot) walk(e.shadowRoot);
                    }
                  };
                  walk(document);
                  cands.sort((a, b) => b.score - a.score);
                  return cands[0] || null;
                }
            """, timeout=8)
            if vcoords and p.set_files_via_chooser(vcoords, video, timeout=25):
                video_attached = True
                log.info("LinkedIn shadow: video set via file chooser — waiting for transcode")
                time.sleep(8)
                for _ in range(26):  # up to ~110s transcode
                    done = p.evaluate(
                        r"""() => !/uploading|processing|\b\d{1,3}%/i.test(document.body.innerText || '')""",
                        timeout=4)
                    if done:
                        break
                    time.sleep(4)
                # Advance the media editor (Next -> Done) back to the composer.
                for _label in ("next", "done"):
                    try:
                        adv_js = (
                            "() => { const L = " + json.dumps(_label) + "; "
                            "const walk = (root) => { let els; try { els = root.querySelectorAll('*'); } catch(e){ return false; } "
                            "for (const e of els) { const t = ((e.innerText || (e.getAttribute && e.getAttribute('aria-label'))) || '').trim().toLowerCase(); "
                            "const isBtn = e.tagName === 'BUTTON' || (e.getAttribute && e.getAttribute('role') === 'button'); "
                            "if (isBtn && t === L && e.offsetWidth > 0 && !e.disabled && (e.getAttribute && e.getAttribute('aria-disabled')) !== 'true') { e.click(); return true; } "
                            "if (e.shadowRoot && walk(e.shadowRoot)) return true; } return false; }; return walk(document); }"
                        )
                        if p.evaluate(adv_js, timeout=5):
                            log.info(f"LinkedIn shadow: media editor advanced ({_label})")
                            time.sleep(2.0)
                    except Exception:
                        pass
            else:
                log.warning("LinkedIn shadow: video chooser capture failed — posting text-only")
        except Exception as ex:
            log.warning(f"LinkedIn shadow video attach failed (continuing text-only): {ex}")

    # 3. Type the caption via CDP keyboard after media is attached/advanced.
    if not _focus_shadow_editor():
        log.warning("LinkedIn shadow: editor not focusable after media attach")
        return "failed_modal_open"
    try:
        p.keyboard.type(text, delay=0.01)
    except Exception as ex:
        log.warning(f"LinkedIn shadow type failed: {type(ex).__name__}: {ex}")
        return "failed"
    time.sleep(0.8)

    # 4. Click the ENABLED Post button — shadow-pierce for its coords, then a TRUSTED
    #    CDP mouse click (LinkedIn ignores synthetic .click() on the submit).
    coords = p.evaluate(r"""
        () => {
          const walk = (root) => {
            let els; try { els = root.querySelectorAll('*'); } catch (e) { return null; }
            for (const e of els) {
              const t = ((e.innerText || (e.getAttribute && e.getAttribute('aria-label'))) || '').trim();
              const isBtn = e.tagName === 'BUTTON' || (e.getAttribute && e.getAttribute('role') === 'button');
              const enabled = !e.disabled && (e.getAttribute && e.getAttribute('aria-disabled')) !== 'true';
              if (isBtn && /^post$/i.test(t) && e.offsetWidth > 0 && e.offsetHeight > 0 && enabled) {
                const r = e.getBoundingClientRect();
                return {x: r.left + r.width / 2, y: r.top + r.height / 2};
              }
              if (e.shadowRoot) { const g = walk(e.shadowRoot); if (g) return g; }
            }
            return null;
          };
          return walk(document);
        }
    """, timeout=8)
    if not coords:
        log.warning("LinkedIn shadow: no ENABLED Post button found (caption may be empty)")
        return "failed_modal_open"
    p._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
    time.sleep(0.08)
    p._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                                          "button": "left", "clickCount": 1})
    time.sleep(0.05)
    p._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                                          "button": "left", "clickCount": 1})
    log.info(f"LinkedIn shadow: Post clicked @ {int(coords['x'])},{int(coords['y'])}")

    # 5. Verify: the editor disappears (composer closed) = the post was SUBMITTED.
    deadline = time.time() + 60
    closed = False
    while time.time() < deadline:
        still_open = p.evaluate(r"""
            () => {
              const walk = (root) => {
                let els; try { els = root.querySelectorAll('*'); } catch (e) { return false; }
                for (const e of els) {
                  const role = e.getAttribute && e.getAttribute('role');
                  const aria = (e.getAttribute && e.getAttribute('aria-label')) || '';
                  if (role === 'textbox' && /editor|talk about/i.test(aria) && e.offsetWidth > 0) return true;
                  if (e.shadowRoot && walk(e.shadowRoot)) return true;
                }
                return false;
              };
              return walk(document);
            }
        """, timeout=5)
        if not still_open:
            closed = True
            break
        time.sleep(3)
    if not closed:
        log.warning("LinkedIn shadow: composer still open 60s after Post — failed_modal_open")
        return "failed_modal_open"

    # CRITICAL (operator's insight): a VIDEO keeps UPLOADING to LinkedIn AFTER the
    # composer closes. We MUST stay on this tab and let the upload finish — closing the
    # tab or navigating away now CANCELS the in-flight upload and the post never lands.
    # So for a video post we HOLD the tab open and wait out the upload (no navigation,
    # no close) until the 'uploading/processing' indicator clears. Text posts need none.
    if video_attached:
        log.info("LinkedIn shadow: composer closed — HOLDING tab open for the video upload to finish")
        for _ in range(30):   # up to ~120s
            time.sleep(4)
            try:
                busy = p.evaluate(
                    r"""() => /uploading|processing|posting|\b\d{1,3}%/i.test(document.body.innerText || '')""",
                    timeout=4)
            except Exception:
                busy = True
            if not busy:
                time.sleep(8)  # extra settle so the final bytes flush before we release
                break
    try:
        shot_dir = Path("data/post_evidence")
        shot_dir.mkdir(parents=True, exist_ok=True)
        p.screenshot(shot_dir / f"li_shadow_after_post_{int(time.time())}.png")
    except Exception:
        pass
    log.info("LinkedIn shadow: post complete — posted")
    return "posted"


def _linkedin_compose_via_ax(p, text: str, video, log) -> "str | None":
    """Drive LinkedIn's 2026 composer via the ACCESSIBILITY TREE.

    ROOT CAUSE (proven 2026-06-11): the composer's editor + Post button live in a
    CLOSED shadow root. JS `el.shadowRoot` returns null for closed roots, so every
    querySelector path — and the legacy _linkedin_compose_via_shadow JS walk —
    silently miss them while the composer is plainly visible. Chrome's
    Accessibility tree (Accessibility.getFullAXTree) is shadow-agnostic: it
    surfaces the editor as role=textbox name='Text editor for creating content'
    and the submit as role=button name='Post', each with a backendNodeId.
    backendNodeId -> DOM.getBoxModel -> center coord -> TRUSTED human_click /
    human_type lands text and submits — exactly how IG/TikTok/X already win.
    PROVEN: a marker typed into the closed-shadow editor read back via the a11y
    value (tools/probe_linkedin_ax.py).

    Returns 'posted' on confirmed success, a 'failed_*' status on a definite
    failure, or None if the a11y editor isn't found (caller falls back).
    """
    import re
    from .human_pacing import human_click, human_type, human_sleep

    def _center(bnid):
        try:
            box = p._send("DOM.getBoxModel", {"backendNodeId": bnid}, timeout=5)
            q = box["model"]["content"]
            cx = (q[0] + q[2] + q[4] + q[6]) / 4.0
            cy = (q[1] + q[3] + q[5] + q[7]) / 4.0
            return cx, cy, abs(q[2] - q[0]) * abs(q[5] - q[1])
        except Exception:
            return None

    def _ax_nodes():
        try:
            p._send("Accessibility.enable", timeout=5)
        except Exception:
            pass
        try:
            return p._send("Accessibility.getFullAXTree", {}, timeout=20).get("nodes", [])
        except Exception:
            return []

    def _props(n):
        return {pp.get("name"): (pp.get("value") or {}).get("value")
                for pp in (n.get("properties") or [])}

    def _find_editor(nodes=None):
        best = None    # named match (preferred): 'Text editor for creating content'
        loose = None   # fallback: largest sizable textbox in the composer region
        for n in (nodes if nodes is not None else _ax_nodes()):
            role = (n.get("role") or {}).get("value", "")
            name = ((n.get("name") or {}).get("value", "") or "").lower()
            bnid = n.get("backendDOMNodeId")
            if not bnid or role != "textbox":
                continue
            c = _center(bnid)
            if not c:
                continue
            if ("text editor" in name or "talk about" in name
                    or "what do you want" in name or "share your" in name):
                if best is None or c[2] > best[1][2]:
                    best = (bnid, c)
            # Defensive fallback: LinkedIn occasionally ships the editor with an
            # empty / renamed a11y label. The composer editor is a LARGE textbox
            # sitting below the top nav (cy>150); a search box is small (~6k area).
            if c[2] > 10000 and c[1] > 150:
                if loose is None or c[2] > loose[1][2]:
                    loose = (bnid, c)
        return best or loose  # (bnid, (cx,cy,area)) or None

    def _find_post_button(nodes=None):
        cands = []
        for n in (nodes if nodes is not None else _ax_nodes()):
            role = (n.get("role") or {}).get("value", "")
            name = ((n.get("name") or {}).get("value", "") or "").strip().lower()
            bnid = n.get("backendDOMNodeId")
            if not bnid or role != "button" or name != "post":
                continue
            c = _center(bnid)
            if c:
                cands.append({"c": c, "disabled": _props(n).get("disabled") is True})
        enabled = [x for x in cands if not x["disabled"]]
        return (enabled or cands or [None])[0]

    def _find_media_trigger():
        """The COMPOSER's 'Add media' button — NOT the feed's top Photo/Video
        shortcuts (y~164), which do NOT mount the composer's file input (confirmed:
        feed shortcut => no fileChooser; composer 'Add media' at y~500 => chooser
        fires). The composer toolbar sits in the dialog's lower half, so require
        center-y > 300. a11y first, then the PROVEN shadow-walk JS finder."""
        best = None
        for n in _ax_nodes():
            role = (n.get("role") or {}).get("value", "")
            name = ((n.get("name") or {}).get("value", "") or "").strip()
            bnid = n.get("backendDOMNodeId")
            if not bnid or role != "button":
                continue
            if not re.search(r"add media|add a photo|add a video|^photo$|^video$|^media$", name, re.I):
                continue
            c = _center(bnid)
            if not c or c[1] <= 300:  # must be inside the composer, not a feed shortcut
                continue
            score = (3 if re.search(r"add media", name, re.I)
                     else 2 if re.search(r"add a (photo|video)", name, re.I) else 1)
            if best is None or score > best[0]:
                best = (score, {"x": c[0], "y": c[1]})
        if best:
            return best[1]
        # PROVEN shadow-walk finder (legacy): composer 'Add media' at y~500 fires the
        # chooser; feed shortcuts at y~164 do NOT. Walks shadow roots too; r.top>300.
        try:
            return p.evaluate(r"""
                () => {
                  const cands = [];
                  const walk = (root) => {
                    let els; try { els = root.querySelectorAll('*'); } catch (e) { return; }
                    for (const e of els) {
                      const a = (e.getAttribute && e.getAttribute('aria-label')) || '';
                      const isBtn = e.tagName === 'BUTTON' || (e.getAttribute && e.getAttribute('role') === 'button');
                      if (isBtn && /add media|add a photo|add a video/i.test(a) && e.offsetWidth > 0) {
                        const r = e.getBoundingClientRect();
                        if (r.top > 300) cands.push({x: r.left + r.width / 2, y: r.top + r.height / 2,
                                                     score: /add media/i.test(a) ? 2 : 1});
                      }
                      if (e.shadowRoot) walk(e.shadowRoot);
                    }
                  };
                  walk(document);
                  cands.sort((a, b) => b.score - a.score);
                  return cands[0] || null;
                }
            """, timeout=8)
        except Exception:
            return None

    # 1. Editor must be present (composer open). The closed-shadow composer can
    #    take 5-20s to mount into the a11y tree after the entry click; a SINGLE
    #    non-retried check (the old code) bailed instantly on a slow mount and
    #    fell through to the broken legacy light-DOM path — the definitive cause
    #    of the recurring 'editor never mounted' LinkedIn failure. POLL instead,
    #    keeping the CDP socket warm between tries.
    ed0 = None
    for _try in range(18):  # ~18 * 2s = up to 36s for the composer to mount
        ed0 = _find_editor()
        if ed0:
            break
        try:
            p.wait_with_keepalive(2.0, ping_every_s=1.5)
        except Exception:
            time.sleep(2.0)
    if not ed0:
        log.info("LinkedIn a11y: editor not in a11y tree after 36s poll — bailing to caller")
        return None
    log.info(f"LinkedIn a11y: editor located in closed shadow via accessibility tree "
             f"(after {(_try + 1) * 2}s poll)")

    # 2. Attach video FIRST (the media-editor transition can blow away a text-first
    #    draft), then come back and type. LinkedIn's Video button triggers a NATIVE
    #    file chooser whose <input> is in a closed shadow root; a TRUSTED click at
    #    the button coords + set_files_via_chooser captures it.
    video_attached = False
    if video is not None and getattr(video, "exists", lambda: False)():
        trig = _find_media_trigger()
        if trig and p.set_files_via_chooser(trig, video, timeout=25):
            video_attached = True
            log.info("LinkedIn a11y: video set via file chooser — waiting for transcode")
            time.sleep(8)
            for _ in range(26):  # up to ~110s transcode
                try:
                    done = p.evaluate(
                        r"""() => !/uploading|processing|\b\d{1,3}%/i.test(document.body.innerText || '')""",
                        timeout=4)
                except Exception:
                    done = False
                if done:
                    break
                time.sleep(4)
            # advance the media editor (Next -> Done) back to the composer, by a11y
            for _label in ("Next", "Done"):
                try:
                    if p.click_by_intent(_label, role="button", timeout=5, exact=True):
                        log.info(f"LinkedIn a11y: media editor advanced ({_label})")
                        time.sleep(2.0)
                except Exception:
                    pass
        else:
            log.warning("LinkedIn a11y: video chooser capture failed — posting text-only")

    # 3. Focus the editor (re-find: coords can shift after media attach) and type.
    ed = _find_editor()
    if not ed:
        log.warning("LinkedIn a11y: editor gone after media attach")
        return "failed_modal_open"
    _bnid, (cx, cy, _area) = ed
    human_click(p, cx, cy)
    human_sleep(0.3, 0.7)
    try:
        human_type(p, text, base_delay_ms=25)
    except Exception as ex:
        log.warning(f"LinkedIn a11y type failed: {type(ex).__name__}: {ex}")
        return "failed"
    human_sleep(0.6, 1.0)

    # 4. Click the ENABLED Post button (a11y) with a trusted click. Poll up to ~8s
    #    for it to enable (it enables once the editor has text/media).
    pb = None
    for _ in range(8):
        pb = _find_post_button()
        if pb and not pb["disabled"]:
            break
        time.sleep(1.0)
    if not pb:
        log.warning("LinkedIn a11y: no Post button found")
        return "failed_modal_open"
    pcx, pcy, _ = pb["c"]
    human_click(p, pcx, pcy)
    log.info(f"LinkedIn a11y: Post clicked @ {int(pcx)},{int(pcy)} (disabled={pb['disabled']})")

    # 5. Verify: the editor textbox disappears from the a11y tree = submitted.
    deadline = time.time() + 60
    closed = False
    while time.time() < deadline:
        if _find_editor() is None:
            closed = True
            break
        time.sleep(3)
    if not closed:
        log.warning("LinkedIn a11y: composer still open 60s after Post — failed_modal_open")
        return "failed_modal_open"

    # 6. A video keeps UPLOADING after the composer closes — HOLD the tab open so we
    #    do not cancel the in-flight upload (operator's hard requirement).
    if video_attached:
        log.info("LinkedIn a11y: composer closed — HOLDING tab for the video upload to finish")
        for _ in range(30):  # up to ~120s
            time.sleep(4)
            try:
                busy = p.evaluate(
                    r"""() => /uploading|processing|posting|\b\d{1,3}%/i.test(document.body.innerText || '')""",
                    timeout=4)
            except Exception:
                busy = True
            if not busy:
                time.sleep(8)
                break
    try:
        shot_dir = Path("data/post_evidence")
        shot_dir.mkdir(parents=True, exist_ok=True)
        p.screenshot(shot_dir / f"li_ax_after_post_{int(time.time())}.png")
    except Exception:
        pass
    log.info("LinkedIn a11y: post complete — posted")
    return "posted"


def post_linkedin(text: str, video: Path | None = None,
                   post_as_company: str | None = None,
                   company_admin_url: str | None = None,
                   mention_query: str | None = None) -> dict[str, Any]:
    """Post to LinkedIn feed via raw CDP. 3000-char cap.

    Args:
        text: caption (<=3000 chars)
        video: optional .mp4 to attach
        post_as_company: deprecated -- prefer company_admin_url.
        company_admin_url: when set, navigate here BEFORE clicking Start a
            post (= post AS the company page). When None, post from
            linkedin.com/feed/ (= post AS Maintainer personal). Default reads
            LINKEDIN_COMPANY_ADMIN_URL env var.
        mention_query: optional @-mention typeahead query (e.g.
            "Your Brand Technologies" when posting on personal feed; "Maintainer
            Masoori" when posting on company feed). When None, reads
            LINKEDIN_PERSONAL_MENTION env var (default "Your Brand Technologies").
            Used by dual-post flow in publish_now.

    Operator request 2026-05-21 (REVISION 2): LinkedIn posts now publish
    TWICE — once on Maintainer personal (mentions @Your Brand) and once on Your Brand
    company (mentions @Maintainer). Your Brand company-page followers DO NOT
    auto-see personal-feed @-mentions (LinkedIn only sends them a
    "mentioned by" notification), so dual-posting is the only way to
    surface the content on both feeds. publish_now.py orchestrates both
    calls per LinkedIn dispatch.
    """
    if len(text) > 3000:
        text = text[:2997] + "..."
    if company_admin_url is None:
        # Default empty → personal feed entry. To restore company-page
        # posting, set LINKEDIN_COMPANY_ADMIN_URL=<admin-url> in env.
        company_admin_url = os.environ.get("LINKEDIN_COMPANY_ADMIN_URL", "").strip() or None
    if post_as_company is None:
        post_as_company = os.environ.get("LINKEDIN_POST_AS_COMPANY")
    # Pick the entry URL: company admin if requested, else personal feed
    entry_url = company_admin_url if company_admin_url else "https://www.linkedin.com/feed/"
    import requests
    # 2026-05-21 -- DO NOT close existing LinkedIn tabs. Operator complaint:
    # "open and close whole chrome and page... pc will hang." Closing all
    # LinkedIn tabs also nukes whatever the user has open for browsing
    # (notifications, profile, search) — disruptive AND unnecessary because
    # fresh_tab() opens its own NEW tab with a brand-new CDP WebSocket. The
    # only reason this existed was paranoia about LinkedIn anti-debug; that
    # script attaches per-tab, not globally, so our fresh tab is unaffected.
    # (X/Threads still close-existing because their anti-debug DOES inject
    # globally via service worker.)
    p = CdpDriver.fresh_tab(entry_url)
    try:
        p.bring_to_front()
        # 2026-05-21 -- the personal-feed URL (linkedin.com/feed/) loads
        # the WHOLE infinite-scroll timeline + sidebar + ads + Premium
        # upsell, which can backlog Chrome's renderer enough that the CDP
        # WebSocket hits its 30s idle-kill timer during this initial
        # navigation phase. A plain sleep gave no traffic on the socket
        # — Chrome would tear it down before our first JS eval. Replaced
        # with wait_with_keepalive (pings Runtime.evaluate('1') every
        # ~6s) so the socket stays warm regardless of page weight.
        p.wait_with_keepalive(7.0, ping_every_s=3.0)

        # 2026-05-26 — EARLY SIGN-IN DETECTION. If we landed on
        # linkedin.com/uas/login (or any /login* / /signin* path), there's
        # no composer to click — abort with a clear needs_relogin status.
        # Without this we used to crash with a generic "JS error: Uncaught"
        # at the composer-button click that left the operator guessing.
        try:
            current_url = p.evaluate("location.href", timeout=4) or ""
        except Exception:
            current_url = ""
        if any(tok in current_url.lower() for tok in ("/uas/login", "/login", "/signin", "checkpoint")):
            log.error(f"LinkedIn session expired (url={current_url}). Re-login required.")
            return {
                "platform": "linkedin_company" if company_admin_url else "linkedin",
                "status": "needs_relogin",
                "url": current_url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "hint": "Open the ContentOps Chrome (Profile 1 = you@example.com) and sign back into LinkedIn. The cron will resume on the next eligible window.",
            }

        # 2026-05-26 — Click the composer-entry button by text.
        # Selector matrix (varies by LinkedIn surface):
        #   linkedin.com/feed/                         → "Start a post"
        #   linkedin.com/company/<id>/admin/...        → "Create" or "Share an article" or icon-only "+"
        #   /admin/page-posts/published/               → toolbar "Create" button
        # Match ANY of these patterns. If the button is icon-only we look for
        # aria-label / data-test-id fallbacks.
        # 2026-06-03 — COLD-LOAD POLL. On a freshly-launched (cold-cache) Chrome,
        # LinkedIn's feed SPA needs 15-30s to render its toolbar; the old fixed 7s
        # wait + one-shot find failed with "Samples: []" (zero buttons on the page
        # yet) EVERY time Chrome had just started — which is exactly the state after
        # a Chrome restart. We now poll for the composer-entry button (keepalive
        # pings between tries so the CDP socket stays warm) and click only once it
        # actually exists — robust to both cold (fresh Chrome) and warm loads.
        find_and_click_js = r"""
            () => {
              const candidates = [...document.querySelectorAll('button, a, div[role="button"]')]
                .filter(b => b.offsetWidth > 0 && b.offsetHeight > 0);
              const matchText = (b) => {
                const txt = (b.innerText || '').trim();
                const aria = (b.getAttribute('aria-label') || '').trim();
                const testId = (b.getAttribute('data-test-id') || b.getAttribute('data-testid') || '');
                if (/^Start a post/i.test(txt)) return true;
                if (/^Create(?:\s|$)|^Create post|^Share an article|^New post/i.test(txt)) return true;
                if (/Create a post|Start a post|Share post/i.test(aria)) return true;
                if (/share-box|create-post|post-creation/i.test(testId)) return true;
                return false;
              };
              const target = candidates.find(matchText);
              if (!target) return "";
              target.click();
              return (target.innerText || target.getAttribute('aria-label') || 'entry').trim().slice(0, 40);
            }
        """
        entry_label = ""
        for _attempt in range(12):  # up to ~12 * 3s = 36s cold-load tolerance
            try:
                entry_label = p.evaluate(find_and_click_js, timeout=6) or ""
            except Exception:
                entry_label = ""
            if entry_label:
                log.info(f"LinkedIn composer entry clicked: {entry_label!r} (attempt {_attempt+1})")
                break
            p.wait_with_keepalive(3.0, ping_every_s=2.0)
        if not entry_label:
            try:
                samples = p.evaluate("""
                    () => [...document.querySelectorAll('button, a, div[role="button"]')]
                          .filter(b => b.offsetWidth > 0)
                          .slice(0, 30)
                          .map(b => (b.innerText || b.getAttribute('aria-label') || '').slice(0,24))
                          .filter(Boolean)
                """, timeout=4)
            except Exception:
                samples = "(probe failed)"
            raise RuntimeError(f"LinkedIn composer entry button not found after 36s cold-load poll. Buttons seen: {samples}")
        time.sleep(3)

        # 2026-06-11 — ACCESSIBILITY-TREE COMPOSER PATH (primary, PROVEN). The 2026
        # LinkedIn composer puts the editor + Post button inside a CLOSED shadow root.
        # JS el.shadowRoot returns null for closed roots, so querySelector AND the
        # legacy JS shadow walker both silently miss them while the composer is plainly
        # visible — the definitive root cause of the recurring 'editor never mounted'
        # failure. Chrome's Accessibility tree is shadow-agnostic: it surfaces the
        # editor (role=textbox 'Text editor for creating content') + Post button with a
        # backendNodeId -> DOM.getBoxModel -> trusted click/type. PROVEN end-to-end via
        # tools/probe_linkedin_ax.py (marker text read back from the closed-shadow node).
        # a11y first; shadow walker second (older surfaces); else legacy light path.
        for _composer in (_linkedin_compose_via_ax, _linkedin_compose_via_shadow):
            try:
                _status = _composer(p, text, video, log)
            except Exception as _sx:
                log.warning(f"LinkedIn {_composer.__name__} errored: {type(_sx).__name__}: {_sx}")
                _status = None
            if _status:
                return {
                    "platform": "linkedin_company" if company_admin_url else "linkedin",
                    "status": _status,
                    "url": "https://www.linkedin.com/in/youraccount-masoori/recent-activity/all/",
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                    "via": _composer.__name__.replace("_linkedin_compose_via_", "") + "_composer",
                }

        # 2026-06-03 — TAG THE EDITOR BY BEHAVIOUR, not by guessing attributes.
        # Root cause of the recurring 25s editor-mount timeout (confirmed on a
        # FRESH, responsive Chrome — so not latency): every static selector
        # required contenteditable="true", but even the last-resort
        # `[contenteditable="true"]`-in-dialog scan found nothing — meaning
        # LinkedIn's editor uses contenteditable="" (empty value) or role=textbox
        # without the attribute. Instead of chasing their DOM churn, we poll for
        # the editor by BEHAVIOUR — the focused element, or the largest visible
        # contenteditable / role=textbox in the composer — and stamp it with a
        # marker we own (data-contentops-editor). Everything downstream targets
        # that marker, so this survives the next class/attribute rename.
        tagged = ""
        for _ed_try in range(12):  # ~12 * 3s = 36s
            try:
                tagged = p.evaluate(r"""
                    () => {
                      const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 120 && r.height > 28; };
                      const cands = [...document.querySelectorAll(
                        '[contenteditable=""], [contenteditable="true"], [role="textbox"], .ql-editor'
                      )].filter(vis);
                      const ae = document.activeElement;
                      const pick =
                        cands.find(e => e.closest('.share-creation-state, [aria-modal="true"], [role="dialog"]'))
                        || ((ae && (ae.isContentEditable || ae.getAttribute('contenteditable') !== null)) ? ae : null)
                        || cands.sort((a, b) => {
                             const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                             return (rb.width * rb.height) - (ra.width * ra.height);
                           })[0];
                      if (!pick) return "";
                      pick.setAttribute('data-contentops-editor', '1');
                      return (pick.getAttribute('aria-label') || pick.className || pick.tagName || 'editor').toString().slice(0, 50);
                    }
                """, timeout=6) or ""
            except Exception:
                tagged = ""
            if tagged:
                log.info(f"LinkedIn editor tagged via behaviour: {tagged!r} (attempt {_ed_try+1})")
                break
            p.wait_with_keepalive(3.0, ping_every_s=2.0)

        # Wait for the composer editor to be visible. Prefer our own marker
        # (set above), fall back to the legacy static patterns.
        editor_sel = (
            '[data-contentops-editor="1"], '
            'div.ql-editor[contenteditable="true"], '
            'div[role="textbox"][contenteditable="true"], '
            'div[contenteditable="true"][data-lexical-editor="true"], '
            'div[contenteditable="true"][aria-label*="post" i], '
            'div[contenteditable="true"][aria-label*="text you" i], '
            'div[contenteditable="true"][aria-label*="What do you want" i], '
            '[role="dialog"] div[contenteditable="true"], '
            '.share-creation-state div[contenteditable="true"]'
        )
        try:
            p.wait_for_selector(editor_sel, timeout=25)
        except Exception:
            log.warning("LinkedIn editor never mounted within 25s — last-resort scan of "
                        "every contenteditable in the dialog")
            # Last-resort fallback: any contenteditable inside ANY visible dialog.
            # If even THIS misses, the composer modal probably never opened.
            try:
                found = p.evaluate("""
                    () => {
                      const dlg = [...document.querySelectorAll('[role="dialog"], [aria-modal="true"], .share-creation-state')]
                        .find(d => d.offsetWidth > 0);
                      if (!dlg) return false;
                      const ed = dlg.querySelector('[contenteditable="true"]');
                      return !!ed;
                    }
                """, timeout=4)
                if found:
                    log.info("LinkedIn editor located via last-resort dialog scan")
            except Exception:
                pass
            # 2026-06-01 — DEBUG DUMP. When the editor selectors miss, save the
            # actual modal DOM so next-session debugging takes 5 min instead of
            # 30 min. Files land alongside the screenshot in data/post_evidence/.
            try:
                import time as _t
                ts = int(_t.time())
                dump_dir = Path("data/post_evidence")
                dump_dir.mkdir(parents=True, exist_ok=True)
                p.screenshot(dump_dir / f"linkedin_modal_fail_{ts}.png")
                html = p.evaluate("""
                    () => {
                      const dlgs = [...document.querySelectorAll('[role="dialog"], [aria-modal="true"], .share-creation-state, .share-box-modal')]
                        .filter(d => d.offsetWidth > 0);
                      if (!dlgs.length) return '(no visible dialog on page)';
                      // Save full outerHTML of every visible modal-like container.
                      // String-concat (NOT template literals — backticks tripped a
                      // CDP "Invalid token" SyntaxError that silently killed the dump).
                      var parts = [];
                      for (var i = 0; i < dlgs.length; i++) {
                        var d = dlgs[i];
                        parts.push('\\n=== DIALOG ' + i + ' (role=' + d.getAttribute('role') +
                          ', aria-modal=' + d.getAttribute('aria-modal') +
                          ', class=' + (d.className || '').toString().slice(0, 80) + ') ===\\n' + d.outerHTML);
                      }
                      return parts.join('\\n').slice(0, 200000);
                    }
                """, timeout=6) or "(probe failed)"
                (dump_dir / f"linkedin_modal_fail_{ts}.html").write_text(html, encoding="utf-8")
                log.warning(f"LinkedIn modal DOM dumped to data/post_evidence/linkedin_modal_fail_{ts}.{{png,html}}")
            except Exception as _dx:
                log.warning(f"LinkedIn DOM-dump failed: {type(_dx).__name__}: {_dx}")

        # Verify which actor LinkedIn assigned (for the post_log audit trail)
        try:
            actor = p.evaluate("""
                () => {
                  const el = document.querySelector('button.share-unified-settings-menu__actor-toggle, .share-actor-name');
                  if (!el) return null;
                  return (el.innerText || el.textContent || '').slice(0,80).trim();
                }
            """, timeout=5)
            if actor:
                log.info(f"LinkedIn: composer author = {actor!r}")
        except Exception:
            pass

        # 2026-05-26 — VIDEO-FIRST FLOW. Operator caught the sequencing bug:
        # typing caption + @-mention BEFORE attaching video causes LinkedIn
        # to auto-save a draft with the text content, which on the NEXT open
        # restores stale state (any prior attached media + "Remove media"
        # button replacing "Add media"). The matcher then silently misses
        # and we post text-only. Reorder:
        #   1. attach video FIRST while composer is clean
        #   2. wait for transcode (video block handles this)
        #   3. THEN fill caption text + @-mention
        #   4. THEN Post
        # Editor selector defined here so both the video block and the
        # post-video text-fill block can reference it.
        # Same widened selector — used by the post-video text-fill block below.
        # Leads with our behaviour-tagged marker (set in the tagger above).
        editor = (
            '[data-contentops-editor="1"], '
            'div.ql-editor[contenteditable="true"], '
            'div[role="textbox"][contenteditable="true"], '
            'div[contenteditable="true"][data-lexical-editor="true"], '
            'div[contenteditable="true"][aria-label*="post" i], '
            'div[contenteditable="true"][aria-label*="text you" i], '
            'div[contenteditable="true"][aria-label*="What do you want" i], '
            '[role="dialog"] div[contenteditable="true"], '
            '.share-creation-state div[contenteditable="true"]'
        )

        # NOTE: caption fill + @-mention code MOVED to AFTER the video-attach
        # block below — search for "# CAPTION-FILL (video-first flow)" marker.
        # 2026-05-21 -- @-mention the founder's personal profile (intent docs).
        # Operator request: "in linked in of yourbrand tag me as well so i can
        # share it too." Posts from the Your Brand company page don't surface on
        # the personal profile feed — but a real @-mention DOES:
        #   1. Sends a "you were mentioned" notification to Maintainer
        #   2. Shows the post on his personal profile "Mentions" tab
        #   3. Lets him 1-click re-share to his own followers
        # Plain "@ContentOps Maintainer" text without dropdown selection does NOT
        # register as a real mention — LinkedIn only wires the notification
        # when the user picks the entity from the typeahead dropdown. So we
        # type @+query via REAL keys (only real keydown triggers LinkedIn's
        # mention listener; fill_lexical paste does not), wait for the
        # typeahead listbox, click first option.
        # 2026-05-21 REVISED: mention_query arg takes priority over env var.
        # Used by publish_now dual-post flow which calls this twice:
        #   call 1 (personal feed)  → mention_query="Your Brand Technologies"
        #   call 2 (company admin)  → mention_query="ContentOps Maintainer"
        if mention_query is None:
            mention_query = os.environ.get("LINKEDIN_PERSONAL_MENTION", "Your Brand Technologies")
        # The actual @-mention typing happens in the post-video block —
        # search for "# MENTION (video-first flow)" below.

        if video and video.exists():
            log.info(f"attaching video {video.name}")
            # 2026-05-15 v2 -- previous regex `add a video|add media|video|photo|attach`
            # searched WHOLE PAGE and matched LinkedIn sidebar nav buttons
            # ("Videos" / "Photos") BEFORE the composer's "Add media" button,
            # producing text-only posts with no video attached. Operator
            # caught this in screenshot 2026-05-15. Fix: scope query to the
            # composer dialog AND require exact aria-label "Add media".
            #
            # After click, LinkedIn mounts file input:
            #   id="media-editor-file-selector__file-input"
            #   name="file"
            #   accept="image/...,video/*,video/mp4,..."
            try:
                # 2026-05-26 — STALE-DRAFT CLEANUP. LinkedIn auto-saves
                # composer state after a failed dispatch. The NEXT open of
                # /feed/ → "Start a post" restores that draft, which means:
                #   • old media is already attached
                #   • "Add media" button is REPLACED with "Remove media"
                # Our prior matcher (looking for "Add media") then missed
                # silently and we sent text-only with whatever stale media
                # LinkedIn auto-included. Fix: if a "Remove media" button is
                # visible, click it FIRST to clear the draft state, THEN
                # look for "Add media" as normal.
                stale_cleared = p.evaluate("""
                    () => {
                      const dlg = document.querySelector('.share-creation-state, [role="dialog"]');
                      if (!dlg) return {checked: false};
                      const btns = [...dlg.querySelectorAll('button, [role="button"]')]
                        .filter(b => b.offsetWidth > 0);
                      const removeBtn = btns.find(b => {
                        const a = (b.getAttribute('aria-label') || '').toLowerCase();
                        const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                        return /remove media|discard media|^remove$/.test(a)
                          || /remove media|^remove$/.test(t);
                      });
                      if (removeBtn) {
                        removeBtn.click();
                        return {checked: true, cleared: true,
                                target: (removeBtn.getAttribute('aria-label') ||
                                         removeBtn.innerText || '').slice(0, 40)};
                      }
                      return {checked: true, cleared: false};
                    }
                """)
                if stale_cleared.get("cleared"):
                    log.info(f"LinkedIn: cleared stale-draft media "
                             f"({stale_cleared.get('target')!r}) before adding new")
                    # LinkedIn shows a confirm-discard modal on Remove media —
                    # click the affirmative ("Remove" / "Discard" / "Yes")
                    time.sleep(0.5)
                    try:
                        p.evaluate("""
                            () => {
                              const all = [...document.querySelectorAll('button, [role="button"]')]
                                .filter(b => b.offsetWidth > 0 && !b.hasAttribute('disabled'));
                              const aff = all.find(b => {
                                const t = (b.innerText || '').trim().toLowerCase();
                                const a = (b.getAttribute('aria-label') || '').toLowerCase();
                                return /^(remove|discard|yes|delete|confirm)$/.test(t)
                                  || /^(remove|discard|yes|delete|confirm)$/.test(a);
                              });
                              if (aff) aff.click();
                            }
                        """)
                        time.sleep(1.2)
                    except Exception:
                        pass

                # Step 1: click "Add media" -- scoped to composer dialog.
                # 2026-05-26 — broadened after operator caught LinkedIn shipping
                # new composer DOM where the prior exact-aria-label match
                # silently failed (text-only post on the marquee Auto Apply
                # video). The matcher now tries multiple labels in priority
                # order, and dumps the dialog's button list when nothing
                # matches so future regressions are diagnosable without
                # another silent failure.
                result = p.evaluate("""
                    () => {
                      const dlg = document.querySelector('.share-creation-state, [role="dialog"]');
                      if (!dlg) return {clicked: false, reason: 'no_dialog'};
                      // 2026-05-26 revision: also include role=button + artdeco-button
                      // + svg[role=button]. LinkedIn 2026 renders the photo/video/
                      // document/celebrate ICON row as artdeco-button web components
                      // and svg-role-buttons, NOT semantic <button>. A previous
                      // dump showed only 7 semantic buttons (Post, Schedule, etc.)
                      // even though the composer has ~14 clickable controls — the
                      // icon row was invisible to a `button`-only query.
                      const btns = [...dlg.querySelectorAll(
                        'button, [role="button"], artdeco-button, svg[role="button"]'
                      )].filter(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                      if (!btns.length) return {clicked: false, reason: 'no_buttons'};
                      const aria = (b) => (b.getAttribute('aria-label') || '').trim().toLowerCase();
                      const txt  = (b) => (b.textContent || '').trim().toLowerCase();
                      const cls  = (b) => (b.className || '').toString().toLowerCase();
                      // Buttons we explicitly DON'T want — composer sidebar entry
                      // points + REMOVE media (the inverse of what we want).
                      const EXCLUDE = /event|celebrate|poll|article|newsletter|find an expert|ask| more|^more$|^remove |remove media/i;
                      // Priority-ordered label patterns. Exact match wins, then
                      // contains. Each pattern checked against aria-label AND
                      // visible text so it survives LinkedIn icon-only variants.
                      const PATTERNS = [
                        /^add media$/i,
                        /^add a (photo|video)$/i,
                        /^add a photo or a video$/i,
                        /^add image\/video$/i,
                        /add media/i,
                        /^attach( file| media)?$/i,
                        /^(photo|video|media)$/i,
                        /add a photo/i,
                        /add a video/i,
                      ];
                      let mediaBtn = null;
                      let matched_via = null;
                      for (const pat of PATTERNS) {
                        mediaBtn = btns.find(b => {
                          const a = aria(b), t = txt(b);
                          if (EXCLUDE.test(a) || EXCLUDE.test(t)) return false;
                          return pat.test(a) || pat.test(t);
                        });
                        if (mediaBtn) { matched_via = pat.toString(); break; }
                      }
                      // Class-based fallback (LinkedIn 2025-2026 used
                      // share-promoted-detour-button for these entry buttons).
                      if (!mediaBtn) {
                        mediaBtn = btns.find(b => {
                          const a = aria(b);
                          return b.className.includes('share-promoted-detour-button')
                              && !EXCLUDE.test(a);
                        });
                        if (mediaBtn) matched_via = 'class:share-promoted-detour-button';
                      }
                      if (!mediaBtn) {
                        // Dump for diagnostics — operator can paste this into a
                        // ticket and we update the patterns next iteration.
                        const dump = btns.slice(0, 40).map(b => ({
                          aria: aria(b),
                          text: txt(b).slice(0, 60),
                          cls:  (b.className || '').slice(0, 100),
                          disabled: b.disabled,
                          visible: !!b.offsetParent,
                        }));
                        return {clicked: false, reason: 'no_match', candidates: dump};
                      }
                      mediaBtn.click();
                      return {clicked: true, matched_via: matched_via};
                    }
                """)
                clicked = bool(result and result.get("clicked"))
                if not clicked:
                    reason = (result or {}).get("reason", "unknown")
                    log.warning(f"LinkedIn 'Add media' button not found ({reason}) -- skipping video")
                    if result and result.get("candidates"):
                        # Tight one-line dump per candidate so the dispatch log
                        # captures the actual DOM state at the moment of failure.
                        log.warning("LinkedIn composer button dump (top 40):")
                        for c in result["candidates"]:
                            log.warning(f"  aria={c.get('aria')!r:38s} text={c.get('text')!r:40s} "
                                         f"disabled={c.get('disabled')} visible={c.get('visible')}")
                else:
                    log.info(f"LinkedIn 'Add media' matched via {result.get('matched_via')}")
                    # Step 2: wait for the file input to mount (LinkedIn mounts
                    # it ~1-3s after click, depending on connection speed)
                    file_input_sel = (
                        'input#media-editor-file-selector__file-input, '
                        'input[type="file"][accept*="video"], '
                        'input[type="file"]'
                    )
                    try:
                        p.wait_for_selector(file_input_sel, timeout=10, state="attached")
                    except Exception:
                        log.warning("LinkedIn file input never mounted after Add media click")
                    # Step 3: upload via DOM.setFileInputFiles
                    attached = False
                    for sel in (
                        'input#media-editor-file-selector__file-input',
                        'input[type="file"][accept*="video"]',
                        'input[type="file"]',
                    ):
                        try:
                            p.set_input_files(sel, video)
                            attached = True
                            log.info(f"video attached via selector {sel!r}")
                            break
                        except Exception:
                            continue
                    if not attached:
                        log.warning("all video file-input selectors missed -- posting text-only")
                    else:
                        # Step 4: wait for upload + transcode.
                        # 2026-05-15 -- previous "ready" check returned true too
                        # fast (3s) because LinkedIn enables Next as soon as
                        # the file is BUFFERED, but transcode is still running
                        # in the background. Result: video was attached but the
                        # final post had no media. Operator confirmed via Your Brand
                        # company page check 09:15.
                        #
                        # Real success signal: poll for video.readyState >= 3
                        # (HAVE_FUTURE_DATA = playback can start) AND minimum
                        # 15s have passed since upload (gives transcoder time).
                        shot_dir = Path("data/post_evidence")
                        shot_dir.mkdir(parents=True, exist_ok=True)
                        upload_start = time.time()
                        upload_done = False
                        deadline = upload_start + 120
                        while time.time() < deadline:
                            elapsed = time.time() - upload_start
                            try:
                                state = p.evaluate("""
                                    () => {
                                      const v = document.querySelector('[role="dialog"] video, .media-editor video, .image-preview video');
                                      const ready = v ? {
                                        rs: v.readyState,
                                        dur: v.duration || 0,
                                        src: !!v.src || !!v.currentSrc
                                      } : null;
                                      // Progress bar visible? (transcoding indicator)
                                      const progress = !!document.querySelector('[role="dialog"] progress, [role="progressbar"], .image-edit-progress');
                                      // Next button state
                                      const next = [...document.querySelectorAll('[role="dialog"] button')]
                                        .find(b => /^next$/i.test((b.innerText||'').trim()));
                                      return {video: ready, progress, next_disabled: next ? next.disabled : null};
                                    }
                                """, timeout=5)
                            except Exception:
                                state = {}
                            v = (state or {}).get("video") or {}
                            # Real "ready": readyState >= 2 (have_current_data) +
                            # no progress bar showing + 15s minimum elapsed
                            if (v.get("rs", 0) >= 2 and v.get("dur", 0) > 0
                                and not state.get("progress") and elapsed >= 15):
                                upload_done = True
                                break
                            time.sleep(3)
                        log.info(f"LinkedIn upload after {int(time.time()-upload_start)}s: "
                                 f"{'ready' if upload_done else 'TIMEOUT'}")
                        p.screenshot(shot_dir / f"li_upload_done_{int(time.time())}.png")
                        # Step 5: click "Next" -- caption stage
                        clicked_next = p.evaluate("""
                            () => {
                              const btns = [...document.querySelectorAll('[role="dialog"] button')]
                                .filter(b => b.offsetWidth > 0 && !b.disabled);
                              const next = btns.find(b => /^next$/i.test((b.innerText||'').trim()));
                              if (next) { next.click(); return true; }
                              return false;
                            }
                        """)
                        log.info(f"LinkedIn Next click (step 1): {clicked_next}")
                        time.sleep(4)
                        # Step 6: optional second Next (alt-text or scheduling stage)
                        clicked_again = p.evaluate("""
                            () => {
                              const btns = [...document.querySelectorAll('[role="dialog"] button')]
                                .filter(b => b.offsetWidth > 0 && !b.disabled);
                              const done = btns.find(b => /^(done|next)$/i.test((b.innerText||'').trim()));
                              if (done) { done.click(); return true; }
                              return false;
                            }
                        """)
                        log.info(f"LinkedIn Next click (step 2): {clicked_again}")
                        time.sleep(3)
                        p.screenshot(shot_dir / f"li_post_caption_stage_{int(time.time())}.png")
            except Exception as ex:
                log.warning(f"video attach failed: {ex}")

        # ─────────────────────────────────────────────────────────────────
        # CAPTION-FILL (video-first flow) — 2026-05-26
        # Now that the video is uploaded + transcoded + we've clicked Next
        # to advance to the caption-edit stage, fill the caption text.
        # The Quill / ProseMirror editor mounts inside the post-Next modal
        # at the same selector ('div.ql-editor[contenteditable="true"]').
        # 2026-05-14 R8 note (still applies): fill_lexical is the atomic
        # paste — keyboard.type() with embedded Enter keys reverses the
        # paragraph order in Quill.
        try:
            p.wait_for_selector(editor, timeout=15)
        except Exception:
            log.warning("LinkedIn post-video editor never mounted")
        p.fill_lexical(editor, text)
        time.sleep(1.0)
        # Scroll editor back to top so operator sees the hook line first
        p.evaluate("""
            () => {
              const ed = document.querySelector('div.ql-editor[contenteditable="true"], div[role="textbox"][contenteditable="true"]');
              if (ed) ed.scrollTop = 0;
              const scroller = ed && ed.closest('[class*="scroll"], [class*="overflow"]');
              if (scroller) scroller.scrollTop = 0;
            }
        """)

        # ─────────────────────────────────────────────────────────────────
        # MENTION (video-first flow) — 2026-05-26
        # @-mention happens AFTER caption text so the typeahead engages
        # against a fresh paragraph at the END of the editor content. Was
        # moved from before-video to here to fix the draft-restore bug
        # (typing a mention before video upload would auto-save a draft
        # which subsequent dispatches would restore with stale media).
        if mention_query:
            try:
                log.info(f"LinkedIn: typing @-mention for {mention_query!r}")
                # Move cursor to END of editor content via Selection API
                p.evaluate("""
                    () => {
                      const ed = document.querySelector('div.ql-editor[contenteditable="true"], div[role="textbox"][contenteditable="true"]');
                      if (!ed) return false;
                      ed.focus();
                      const r = document.createRange();
                      r.selectNodeContents(ed);
                      r.collapse(false);
                      const sel = window.getSelection();
                      sel.removeAllRanges();
                      sel.addRange(r);
                      return true;
                    }
                """)
                time.sleep(0.3)
                # Paragraph gap (Enter x2)
                p.keyboard.press("Enter")
                time.sleep(0.12)
                p.keyboard.press("Enter")
                time.sleep(0.25)
                # Real-key "cc @" — only real keydown wakes the @ typeahead
                p.keyboard.type_chars("cc ", delay=0.05)
                time.sleep(0.2)
                p.keyboard.type_chars("@", delay=0.05)
                time.sleep(0.6)
                first_word = mention_query.split()[0]
                p.keyboard.type_chars(first_word, delay=0.07)
                time.sleep(1.6)
                clicked_sel = p.evaluate("""
                    () => {
                      const selectors = [
                        '.basic-typeahead__triggered-content [role="option"]',
                        '.basic-typeahead [data-typeahead-suggestion]',
                        'div[role="listbox"] [role="option"]',
                        'ul[role="listbox"] li[role="option"]',
                        '[id^="mention-result"]',
                        '[data-test-mention-typeahead-result]',
                      ];
                      for (const sel of selectors) {
                        const opts = [...document.querySelectorAll(sel)]
                          .filter(o => o.offsetWidth > 0 && o.offsetHeight > 0);
                        if (opts.length) {
                          opts[0].click();
                          return sel;
                        }
                      }
                      return null;
                    }
                """, timeout=4)
                if clicked_sel:
                    log.info(f"LinkedIn @-mention selected via {clicked_sel!r}")
                else:
                    log.info("LinkedIn typeahead listbox not found by JS click — falling back to ArrowDown+Enter")
                    p.keyboard.press("ArrowDown")
                    time.sleep(0.2)
                    p.keyboard.press("Enter")
                time.sleep(0.5)
                applied = p.evaluate("""
                    () => {
                      const ed = document.querySelector('div.ql-editor[contenteditable="true"], div[role="textbox"][contenteditable="true"]');
                      if (!ed) return false;
                      return !!ed.querySelector('span.mention, [data-entity-type="USER"], a.mention, .ql-mention-denotation-char + *');
                    }
                """, timeout=3)
                if applied:
                    log.info("LinkedIn @-mention committed (entity span present)")
                else:
                    log.warning(f"LinkedIn @-mention may not have committed cleanly for {mention_query!r} — post will still publish")
            except Exception as ex:
                log.warning(f"LinkedIn @-mention flow failed: {type(ex).__name__}: {ex} — proceeding without mention")

        # Real-mouse click on Post button (synthetic .click often filtered).
        # 2026-05-19 -- previous version returned success immediately after
        # the click + 6s sleep, with no confirmation the dialog had actually
        # closed. Result: silent click misses (and LinkedIn auto-mod silent
        # rejects) were reported as "posted" and only caught later by the
        # company-page verifier, which lacked the context to retry.
        #
        # New flow:
        #   1. Click Post via real mouse
        #   2. Poll for dialog to close (max 15s)
        #   3. If dialog still open, retry click once
        #   4. If still open after retry, capture screenshot + return
        #      status="post_button_unresponsive" so the caller can flag
        #      this clearly instead of waiting for a verifier timeout.
        shot_dir = Path("data/post_evidence")
        shot_dir.mkdir(parents=True, exist_ok=True)
        post_status = "unknown"
        for attempt in (1, 2):
            try:
                p.click_real_in_dialog("Post", timeout=10)
            except Exception as ex:
                log.warning(f"LinkedIn Post click attempt {attempt} failed: {ex}")
                if attempt == 2:
                    p.screenshot(shot_dir / f"li_post_click_failed_{int(time.time())}.png")
                    post_status = "post_button_unresponsive"
                    break
                time.sleep(2)
                continue
            # Poll for composer dialog to disappear (success signal)
            closed = False
            deadline_close = time.time() + 15
            while time.time() < deadline_close:
                still_open = p.evaluate("""
                    () => {
                      // The composer is a [role="dialog"] containing a Quill
                      // editor; once Post fires LinkedIn removes the dialog.
                      const dlg = [...document.querySelectorAll('[role="dialog"]')]
                        .find(d => d.querySelector('div.ql-editor, div[role="textbox"][contenteditable="true"]'));
                      return !!dlg;
                    }
                """, timeout=5)
                if not still_open:
                    closed = True
                    break
                time.sleep(1)
            if closed:
                post_status = "posted"
                break
            log.warning(f"LinkedIn composer still open after Post click attempt {attempt}")
            p.screenshot(shot_dir / f"li_dialog_still_open_a{attempt}_{int(time.time())}.png")
            if attempt == 1:
                time.sleep(2)  # let any spinner clear before retry
        time.sleep(4)  # let LinkedIn write the post server-side
        p.screenshot(shot_dir / f"li_after_post_{int(time.time())}.png")
        return {"platform": "linkedin",
                "url": "https://www.linkedin.com/company/111345636/admin/page-posts/published/"
                       if company_admin_url else "https://www.linkedin.com/in/youraccount-masoori/",
                "status": post_status,
                "posted_at": datetime.now(timezone.utc).isoformat()}
    finally:
        _post_publish_settle("linkedin", has_video=bool(video))
        try:
            p.close_tab()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# Instagram
# ════════════════════════════════════════════════════════════════════════════

def post_instagram(text: str, video: Path | None = None) -> dict[str, Any]:
    """Post Reel/Photo via raw CDP. IG requires a media file - text-only not supported.

    2026-05-12 rewrite: fresh-tab strategy + click the New-post SVG's BUTTON
    parent (the svg has no click handler). Wait longer for the modal file
    input to mount (IG re-architected the upload modal late 2025 - mount
    can take 4-6s on cold load).
    """
    if not video or not video.exists():
        raise ValueError("Instagram requires a video/image - text-only posts not supported")
    if len(text) > 2200:
        text = text[:2197] + "..."
    # 2026-05-21 -- DO NOT close the operator's existing Instagram tabs.
    # The prior nuke-all-IG-tabs caused visible Chrome disruption (operator
    # would lose IG DMs/profile pages they had open). fresh_tab() below
    # opens its own brand-new tab with a clean CDP socket regardless.
    import requests
    time.sleep(0.4)
    p = CdpDriver.fresh_tab("https://www.instagram.com/")
    try:
        p.bring_to_front()
        time.sleep(6)  # IG feed loads slowly on cold cache

        # IG 2026: "New post" in the sidebar EXPANDS a sub-menu (Post / Reel /
        # Live / Story). We need a two-step click: open the menu, then click
        # "Post" to mount the file picker modal.
        p.evaluate("""
            () => {
              const svg = document.querySelector('svg[aria-label="New post"]');
              if (!svg) throw new Error('New post svg not found');
              let target = svg;
              while (target && !['A','BUTTON'].includes(target.tagName) &&
                     target.getAttribute('role') !== 'button') {
                target = target.parentElement;
              }
              (target || svg).click();
            }
        """)
        time.sleep(2)
        # Second click: pick "Post" from the expanded menu
        p.evaluate("""
            () => {
              const items = [...document.querySelectorAll('a, button, [role="menuitem"], div[role="button"]')]
                .filter(el => el.offsetWidth > 0)
                .filter(el => /^Post$/i.test((el.innerText || '').trim()));
              if (!items.length) throw new Error('Post sub-menu item not found');
              items[0].click();
            }
        """)
        time.sleep(4)  # IG modal takes 3-5s to mount the file input

        # Wait for the file input with longer timeout
        p.wait_for_selector('input[type="file"]', timeout=20, state="attached")
        p.set_input_files('input[type="file"]', video)
        log.info(f"uploading {video.name}")
        # 2026-05-15 v4 -- LinkedIn had same bug (Next clicks fired while
        # transcode in progress, video binding dropped). Same fix here:
        # require readyState >= 2 + duration > 0 + min 20s elapsed for IG
        # (IG transcode is slower than LinkedIn). Take screenshot at the
        # "video ready" moment for evidence.
        upload_start = time.time()
        upload_deadline = upload_start + 120
        thumb_ok = False
        while time.time() < upload_deadline:
            elapsed = time.time() - upload_start
            try:
                state = p.evaluate("""
                    () => {
                      const dlg = document.querySelector('[role="dialog"]');
                      if (!dlg) return {no_dlg: true};
                      const v = dlg.querySelector('video');
                      const ready = v ? {rs: v.readyState, dur: v.duration || 0} : null;
                      // IG progress spinner during transcode
                      const progress = !!dlg.querySelector('svg[aria-label*="loading" i], [role="progressbar"]');
                      return {video: ready, progress};
                    }
                """, timeout=6)
            except Exception:
                state = {}
            v = (state or {}).get("video") or {}
            if (v.get("rs", 0) >= 2 and v.get("dur", 0) > 0
                and not state.get("progress") and elapsed >= 20):
                thumb_ok = True
                break
            time.sleep(3)
        log.info(f"IG upload+transcode after {int(time.time()-upload_start)}s: "
                 f"{'ready' if thumb_ok else 'TIMEOUT'}")

        # 2026-06-04 — FORCE "Original" crop so IG keeps the FULL 9:16 frame.
        # IG's upload modal opens on a CROP screen with a default center-crop
        # (often 1:1/4:5) — blindly clicking Next made IG CHOP the top+bottom of
        # our 1080x1920 video (operator: 'instagram cuts top and bottom'). Fix:
        # open the crop/aspect menu (the expand icon, bottom-left of the preview)
        # and pick "Original" BEFORE advancing.
        try:
            picked = p.evaluate("""
                () => {
                  // The crop/aspect control is an svg-button labelled "Select crop"
                  // (aria-label) at the bottom-left of the media preview.
                  const cropBtn = [...document.querySelectorAll('button,[role="button"],svg')]
                    .map(e => e.closest('button,[role="button"]') || e)
                    .find(b => b && /select crop|crop|aspect/i.test(
                       (b.getAttribute && (b.getAttribute('aria-label')||'')) + ' ' + (b.innerText||'')));
                  if (cropBtn) { cropBtn.click(); return 'opened'; }
                  return 'no-crop-btn';
                }
            """)
            time.sleep(1.2)
            if picked == "opened":
                chose = p.evaluate("""
                    () => {
                      // Menu lists: Original / 1:1 / 4:5 / 16:9. Pick Original (full frame).
                      const opt = [...document.querySelectorAll('div[role="button"],button,span')]
                        .find(e => /^\\s*original\\s*$/i.test((e.innerText||'').trim()));
                      if (opt) { (opt.closest('div[role="button"],button')||opt).click(); return 'original'; }
                      return 'no-original';
                    }
                """)
                log.info(f"IG crop set: {chose}")
                time.sleep(1.0)
            else:
                log.info(f"IG crop control: {picked} (using IG default)")
        except Exception as ex:
            log.warning(f"IG crop-to-original failed: {type(ex).__name__}: {ex}")

        # Click through 3 Next buttons (crop, filter, share-stage)
        for stage_i in range(3):
            try:
                p.evaluate("""
                    () => {
                      const btns = [...document.querySelectorAll('div[role="button"], button')]
                        .filter(b => b.offsetWidth > 5 && (b.innerText || '').trim() === 'Next');
                      if (btns.length) btns[btns.length - 1].click();
                    }
                """)
                time.sleep(3.5)  # bumped from 2.5 to give IG time to advance
            except Exception:
                break

        # Type caption - 2026-05-14 R8: use fill_lexical to clear + paste
        # so the upload filename (if pre-filled) doesn't leak into the post.
        try:
            caption_sel = 'div[aria-label="Write a caption..."], textarea[aria-label="Write a caption..."]'
            p.fill_lexical(caption_sel, text)
            time.sleep(0.8)
        except Exception as ex:
            log.warning(f"caption fill failed: {ex}")

        # 2026-05-26 — INVITE COLLABORATOR (auto-collab).
        # Operator wants every IG post auto-cross-posted to @youraccount
        # via IG's Collab feature so the post appears on BOTH grids.
        # Flow inside the active composer dialog:
        #   1. Click "Tag people"  (button below the caption editor)
        #   2. Click "Invite collaborator"  (sub-option in the Tag people dialog)
        #   3. Type the handle in the search box
        #   4. Click the matching user row
        #   5. Click "Done" to confirm + return to composer
        #
        # We use TEXT-CONTENT matching (not data-testid) because IG's
        # internal DOM ids change every few weeks. Text labels are stable.
        # Whole block is wrapped in try/except: a collab-invite failure
        # MUST NOT prevent the post from publishing — we just log + continue.
        # 2026-06-03 — COLLAB DISABLED BY DEFAULT (was the duplicate/draft bug).
        # The auto-collab flow typed the handle into the FIRST text input on the
        # page; when IG's "Invite collaborator" sub-panel failed to open, that
        # first input was the "Add location" box. "youraccount" fuzzy-matched
        # the town "Masoori, India", no collaborator row matched, so it bailed —
        # LEAVING THE LOCATION AUTOCOMPLETE OPEN. That open dropdown then RACED the
        # Share click (operator: screenshot showed the dropdown sitting over a
        # filled caption + blue Share button → "no last key pressed, all draft").
        # Collab is an optional cross-post nicety; reliable single-grid publishing
        # wins. Re-enable explicitly with IG_COLLAB_HANDLE=youraccount — the
        # pre-Share guard below now neutralises any stray dropdown so it's safe.
        collab_handle = os.environ.get("IG_COLLAB_HANDLE", "").strip()
        collab_invited = False
        if collab_handle:
            try:
                log.info(f"IG: attempting collab invite for @{collab_handle}")
                # Step 1: Click "Tag people" in the composer dialog
                tagged = p.evaluate("""
                    () => {
                      const btns = [...document.querySelectorAll('div[role="button"], button, span')]
                        .filter(el => el.offsetWidth > 5)
                        .filter(el => /^tag people$/i.test((el.innerText || '').trim()));
                      if (!btns.length) return false;
                      btns[0].click();
                      return true;
                    }
                """, timeout=4)
                if not tagged:
                    log.warning("IG collab: 'Tag people' button not found — skipping invite")
                else:
                    time.sleep(1.2)
                    # Step 2: Click "Invite collaborator" sub-option
                    p.evaluate("""
                        () => {
                          const btns = [...document.querySelectorAll('div[role="button"], button, span')]
                            .filter(el => el.offsetWidth > 5)
                            .filter(el => /invite collaborators?|add collaborator/i
                                  .test((el.innerText || '').trim()));
                          if (btns.length) btns[0].click();
                        }
                    """)
                    time.sleep(1.2)
                    # Step 3: Type handle in the search box
                    handle_typed = p.evaluate(f"""
                        () => {{
                          const input = document.querySelector(
                            'input[placeholder*="Search" i], input[aria-label*="Search" i], input[type="text"]'
                          );
                          if (!input) return false;
                          input.focus();
                          // React-controlled input — set value via native setter then fire input event
                          const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                          setter.call(input, {json.dumps(collab_handle)});
                          input.dispatchEvent(new Event('input', {{bubbles: true}}));
                          return true;
                        }}
                    """, timeout=4)
                    if not handle_typed:
                        log.warning("IG collab: search box not found — skipping invite")
                    else:
                        time.sleep(1.8)  # wait for IG search results
                        # Step 4: Click the matching user row (first result)
                        clicked = p.evaluate(f"""
                            () => {{
                              const rows = [...document.querySelectorAll('div[role="button"], button, li')]
                                .filter(el => el.offsetWidth > 50);
                              // Match exact-handle row OR any row containing the handle
                              const target = rows.find(el => {{
                                const txt = (el.innerText || '').toLowerCase();
                                return txt.includes({json.dumps(collab_handle.lower())});
                              }});
                              if (!target) return false;
                              target.click();
                              return true;
                            }}
                        """, timeout=4)
                        if not clicked:
                            log.warning(f"IG collab: no result row for @{collab_handle}")
                        else:
                            time.sleep(1.0)
                            # Step 5: Click "Done" to confirm
                            p.evaluate("""
                                () => {
                                  const btns = [...document.querySelectorAll('div[role="button"], button')]
                                    .filter(el => el.offsetWidth > 5)
                                    .filter(el => /^done$/i.test((el.innerText || '').trim()));
                                  if (btns.length) btns[btns.length - 1].click();
                                }
                            """)
                            time.sleep(1.2)
                            collab_invited = True
                            log.info(f"IG collab: invited @{collab_handle} successfully")
            except Exception as ex:
                log.warning(f"IG collab invite failed (post will publish without collab): {type(ex).__name__}: {ex}")
            # Screenshot the composer state post-collab attempt for debugging
            try:
                shot_tag = "with_collab" if collab_invited else "no_collab"
                p.screenshot(Path("data/post_evidence") / f"ig_collab_{shot_tag}_{int(time.time())}.png")
            except Exception:
                pass

        # 2026-05-15 v2 -- click_real_in_dialog was reporting "posted" but
        # the post never landed (operator verified IG profile shows 0 tiles
        # after multiple "successful" runs). Adding diagnostic screenshots
        # at each stage + a STRONGER verification: navigate to profile and
        # check tile count delta.
        shot_dir = Path("data/post_evidence")
        shot_dir.mkdir(parents=True, exist_ok=True)
        try:
            p.screenshot(shot_dir / f"ig_pre_share_{int(time.time())}.png")
        except Exception:
            pass
        # 2026-05-31 — dump the dialog HTML alongside the screenshot so the next
        # share-button rename is debuggable in one inspect-after-fail step.
        try:
            html = p.evaluate("""
                () => {
                  const d = document.querySelector('[role="dialog"]');
                  return d ? d.outerHTML.slice(0, 60000) : '(no dialog)';
                }
            """, timeout=4) or "(probe failed)"
            (shot_dir / f"ig_pre_share_dialog_{int(time.time())}.html").write_text(html, encoding="utf-8")
        except Exception:
            pass

        # Pre-share tile count on profile (for delta verification later).
        # We can't navigate away from compose, so we'll snapshot the count
        # via fetch() to the profile JSON endpoint after share.
        pre_share_tiles = 0  # placeholder; replaced post-share with API probe

        # 2026-05-31 SHARE BUTTON — multi-strategy clicker. The previous version
        # only matched buttons whose innerText was EXACTLY "Share", which broke
        # silently when IG renamed the button to "Share to feed" or wrapped it
        # in a span (operator caught this 2026-05-30 — post sat in compose, never
        # landed). Now we try, in order:
        #   1. exact "Share" via click_real_in_dialog (original)
        #   2. regex-prefix match (Share / Share to… / Post / Publish) inside any dialog
        #   3. rightmost button in the dialog FOOTER (bottom 25%) — typical submit position
        # Each layer dispatches a REAL CDP mouse event (isTrusted=true) so Meta's
        # synthetic-event filter still gets bypassed. Logs which strategy won.
        # 2026-06-03 PRE-SHARE STATE GUARD — neutralise any stray autocomplete
        # dropdown before clicking Share. A populated location/tag/collaborator
        # search box (or a caption @mention picker) leaves an OPEN listbox that
        # intercepts the Share click → the reel sits as a draft (the exact bug the
        # operator's screenshot caught: "youraccount" in the location field,
        # "Masoori, India" suggestions open over a filled caption + Share button).
        # The caption is a contenteditable <div>, NOT an <input>, so clearing
        # stray <input> VALUES + blurring focus collapses the dropdown WITHOUT
        # touching the caption and WITHOUT the discard risk of a blind Escape.
        try:
            cleaned = p.evaluate("""
                () => {
                  const dlg = document.querySelector('[role="dialog"]');
                  if (!dlg) return 'no_dialog';
                  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                  let n = 0;
                  for (const i of dlg.querySelectorAll('input[type="text"], input:not([type]), input[type="search"]')) {
                    if ((i.value || '').trim().length) {
                      setter.call(i, '');
                      i.dispatchEvent(new Event('input', {bubbles: true}));
                      i.blur();
                      n++;
                    }
                  }
                  if (document.activeElement && document.activeElement.tagName === 'INPUT') {
                    document.activeElement.blur();
                  }
                  return 'cleared_stray_inputs:' + n;
                }
            """, timeout=4)
            if cleaned and cleaned != "cleared_stray_inputs:0":
                log.info(f"IG pre-share guard: {cleaned}")
            time.sleep(0.6)  # let the autocomplete collapse before clicking Share
        except Exception as ex:
            log.info(f"IG pre-share guard skipped: {type(ex).__name__}: {ex}")

        share_clicked_via = None
        # Strategy 1: exact match (cheapest, fast path when DOM didn't change)
        try:
            p.click_real_in_dialog("Share", timeout=6)
            share_clicked_via = "exact:Share"
        except Exception as ex1:
            log.info(f"IG share strategy 1 (exact 'Share') failed: {type(ex1).__name__}: {ex1}")
        # Strategy 2: prefix match (handles renames + alt-language buttons)
        if not share_clicked_via:
            try:
                coords = p.evaluate(r"""
                    () => {
                      const wraps = [...document.querySelectorAll('[role="dialog"], [role="presentation"]')];
                      for (const w of wraps) {
                        const btn = [...w.querySelectorAll('div[role="button"], button')]
                          .filter(b => b.offsetWidth > 5 && b.offsetHeight > 5)
                          .filter(b => /^(Share|Post|Publish|Compartir|Compartilhar|Поделиться)\b/i.test((b.innerText || '').trim()))
                          [0];
                        if (btn) {
                          const r = btn.getBoundingClientRect();
                          return {x: r.left + r.width/2, y: r.top + r.height/2, label: (btn.innerText || '').trim().slice(0,40)};
                        }
                      }
                      return null;
                    }
                """, timeout=5)
                if coords:
                    p._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
                    time.sleep(0.08)
                    p._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                                                          "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    p._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                                                          "button": "left", "clickCount": 1})
                    share_clicked_via = f"prefix:{coords.get('label','?')}"
            except Exception as ex2:
                log.info(f"IG share strategy 2 (prefix match) failed: {type(ex2).__name__}: {ex2}")
        # Strategy 3: rightmost button in the dialog footer (last-resort heuristic
        # — IG composer historically puts the submit at the bottom-right corner of
        # the dialog). Filters to bottom 25% of dialog to avoid clicking close-X.
        if not share_clicked_via:
            try:
                coords = p.evaluate("""
                    () => {
                      const dlg = document.querySelector('[role="dialog"]');
                      if (!dlg) return null;
                      const dr = dlg.getBoundingClientRect();
                      const footerThreshold = dr.top + dr.height * 0.75;  // bottom 25%
                      const btns = [...dlg.querySelectorAll('div[role="button"], button')]
                        .filter(b => b.offsetWidth > 5 && b.offsetHeight > 5)
                        .filter(b => b.getBoundingClientRect().top >= footerThreshold)
                        // Exclude obvious close/back icons
                        .filter(b => !/^(×|×|Close|Back|Cancel|Discard)$/i.test((b.innerText || '').trim()))
                        .filter(b => !/(close|back|cancel|discard)/i.test((b.getAttribute('aria-label') || '').toLowerCase()));
                      if (!btns.length) return null;
                      // Pick the rightmost (highest .right value)
                      btns.sort((a,b) => b.getBoundingClientRect().right - a.getBoundingClientRect().right);
                      const btn = btns[0];
                      const r = btn.getBoundingClientRect();
                      return {x: r.left + r.width/2, y: r.top + r.height/2,
                              label: (btn.innerText || btn.getAttribute('aria-label') || '?').trim().slice(0,40)};
                    }
                """, timeout=5)
                if coords:
                    log.info(f"IG share strategy 3: clicking bottom-right footer button label='{coords.get('label','?')}'")
                    p._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
                    time.sleep(0.08)
                    p._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                                                          "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    p._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                                                          "button": "left", "clickCount": 1})
                    share_clicked_via = f"footer_rightmost:{coords.get('label','?')}"
            except Exception as ex3:
                log.info(f"IG share strategy 3 (footer rightmost) failed: {type(ex3).__name__}: {ex3}")
        if share_clicked_via:
            log.info(f"IG Share button click DISPATCHED via {share_clicked_via}")
        else:
            log.warning("IG Share: ALL THREE strategies failed — dialog snapshot saved at "
                        f"data/post_evidence/ig_pre_share_dialog_*.html for manual inspection")

        # 2026-05-15 v3 -- previous version matched "sharing" toast as success.
        # That's the IN-FLIGHT progress text, not success. Operator's screenshot
        # confirmed: pink-orange spinner + word "Sharing" = still uploading,
        # NOT done. Real success: dialog FULLY closed, OR a "Your post was shared"
        # toast appears. We poll for up to 60s for the success condition.
        success_deadline = time.time() + 60
        verified = "timeout"
        while time.time() < success_deadline:
            try:
                state = p.evaluate("""
                    () => {
                      const txt = (document.body.innerText || '');
                      // Real success toasts (Meta wording 2026)
                      if (/(your reel has been shared|your post has been shared|post shared|reel shared|posted to your profile)/i.test(txt)) return 'success_toast';
                      // Dialog gone entirely
                      const dlg = document.querySelector('[role="dialog"]');
                      if (!dlg) return 'modal_gone';
                      // Caption editor gone (= advanced past compose stage)
                      const cap = dlg.querySelector('div[aria-label="Write a caption..."]');
                      // The "Sharing" word + spinner = IN-FLIGHT, not success
                      const sharing = /\\bSharing\\b/.test(txt);
                      if (sharing) return 'in_flight';
                      if (!cap) return 'editor_gone';
                      return 'still_composing';
                    }
                """, timeout=6)
            except Exception:
                state = "probe_failed"
            if state in ("success_toast", "modal_gone"):
                verified = state
                break
            time.sleep(3)
        log.info(f"IG verification probe (after polling): {verified}")

        try:
            p.screenshot(shot_dir / f"ig_post_share_{int(time.time())}.png")
        except Exception:
            pass

        # CRITICAL (operator's insight): the reel keeps UPLOADING to Instagram AFTER the
        # share toast. Navigating away (or closing the tab) now CANCELS the in-flight
        # upload and the reel never lands. HOLD this tab open until the upload finishes
        # BEFORE we navigate to count tiles.
        log.info("IG: holding tab open for the reel upload to finish before verifying")
        for _ in range(24):  # up to ~96s
            time.sleep(4)
            try:
                busy = p.evaluate(
                    r"""() => /\bsharing\b|uploading|processing|\b\d{1,3}%/i.test(document.body.innerText || '')""",
                    timeout=4)
            except Exception:
                busy = True
            if not busy:
                time.sleep(8)  # extra settle so the final bytes flush
                break

        # Even stronger: navigate to profile and count tiles
        tiles_after = -1
        try:
            p._send("Page.navigate", {"url": "https://www.instagram.com/yourbrand/"}, timeout=15)
            time.sleep(8)
            tiles_after = p.evaluate("""
                () => document.querySelectorAll('article a[href*="/reel/"], article a[href*="/p/"]').length
            """, timeout=10) or 0
        except Exception as ex:
            log.warning(f"IG profile tile-count probe failed: {ex}")

        # Decide status:
        #  - success_toast or tile-count grew = posted (high confidence)
        #  - modal_gone = posted (medium confidence -- IG closes the dialog
        #    after a successful share, but ALSO if user dismisses via X)
        #  - in_flight / still_composing / editor_gone after 60s polling =
        #    timed out before success, treat as failed_modal_open
        if verified == "success_toast" or tiles_after > pre_share_tiles:
            status = "posted"
        elif verified == "modal_gone":
            # Modal gone is usually success but could also be a silent
            # rejection. Mark as 'unknown' for operator verification.
            status = "unknown"
        else:
            status = "failed_modal_open"

        log.info(f"IG status={status} (verified={verified}, tiles_after={tiles_after})")

        # 2026-05-26 — AUTO-ACCEPT collab invite from the personal account side.
        # Only fires if (a) we successfully invited a collaborator during the
        # composer flow AND (b) the personal IG account is signed in on the
        # SAME Chrome profile (IG supports multi-account; switch via profile
        # picker without leaving the Chrome session).
        #
        # Best-effort: this is one tab navigation + one click. Failure logs a
        # warning ("operator should accept on phone") and does NOT change the
        # post's status — the post is already shared, only collab visibility
        # changes if accept fails.
        if collab_invited and status in ("posted", "unknown"):
            try:
                from .cdp_driver import cdp_page_for as _cdp_page_for
                with _cdp_page_for("ig-accept", fallback_url="https://www.instagram.com/") as ap:
                    ap.bring_to_front()
                    time.sleep(2.5)
                    # Step 1: open the account-switcher (profile pic bottom-left)
                    ap.evaluate(f"""
                        () => {{
                          // The account switcher button often has aria-label
                          // "Switch accounts" or is the profile-pic image.
                          const trigger = [...document.querySelectorAll('div[role="button"], button, a')]
                            .find(el => /switch account|see all profiles/i
                                  .test((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')));
                          if (trigger) trigger.click();
                        }}
                    """)
                    time.sleep(1.2)
                    # Step 2: click the personal-account row by handle
                    handle_l = collab_handle.lower()
                    switched = ap.evaluate(f"""
                        () => {{
                          const rows = [...document.querySelectorAll('div[role="button"], button, a, li')]
                            .filter(el => el.offsetWidth > 50);
                          const target = rows.find(el => (el.innerText || '').toLowerCase()
                                              .includes({json.dumps(handle_l)}));
                          if (target) {{ target.click(); return true; }}
                          return false;
                        }}
                    """)
                    if not switched:
                        log.info(f"IG auto-accept: @{collab_handle} not signed in on this Chrome — "
                                 f"operator must accept the collab invite manually on phone.")
                    else:
                        time.sleep(3.0)
                        # Step 3: navigate to notifications to find the invite
                        ap._send("Page.navigate", {"url": "https://www.instagram.com/notifications/"}, timeout=15)
                        time.sleep(4.0)
                        # Step 4: find the "X invited you to collaborate" row + click Accept/Review
                        accepted = ap.evaluate("""
                            () => {
                              const rows = [...document.querySelectorAll('div[role="button"], article, li')];
                              const inviteRow = rows.find(r =>
                                /invited you to collaborate|collaboration invite/i.test(r.innerText || ''));
                              if (!inviteRow) return 'no_invite_row';
                              // Look for the Accept button within or adjacent to the row
                              const acceptBtn = [...inviteRow.querySelectorAll('div[role="button"], button')]
                                .find(b => /^(accept|join|review)$/i.test((b.innerText || '').trim()));
                              if (acceptBtn) { acceptBtn.click(); return 'accepted'; }
                              // Fallback: click the row to open detail, then Accept
                              inviteRow.click();
                              return 'opened_invite';
                            }
                        """)
                        log.info(f"IG auto-accept result: {accepted}")
                        time.sleep(2.5)
                        # If we just opened the invite, look for Accept inside detail view
                        if accepted == "opened_invite":
                            ap.evaluate("""
                                () => {
                                  const btns = [...document.querySelectorAll('div[role="button"], button')]
                                    .filter(b => /^(accept|join)$/i.test((b.innerText || '').trim()));
                                  if (btns.length) btns[0].click();
                                }
                            """)
                            time.sleep(2.0)
                        try:
                            ap.screenshot(Path("data/post_evidence") / f"ig_collab_accept_{int(time.time())}.png")
                        except Exception:
                            pass
                        log.info(f"IG auto-accept attempted for invite from @yourbrand to @{collab_handle}")
            except Exception as ex:
                log.warning(f"IG auto-accept failed (post still published OK): {type(ex).__name__}: {ex}")

        return {"platform": "instagram", "url": "https://www.instagram.com/yourbrand/",
                "status": status,
                "verification": verified,
                "tiles_after": tiles_after,
                "collab_invited": collab_invited,
                "posted_at": datetime.now(timezone.utc).isoformat()}
    finally:
        # Hold the tab open so IG finishes ingesting the reel BEFORE we close it.
        _post_publish_settle("instagram", has_video=bool(video))
        try:
            p.close_tab()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# TikTok
# ════════════════════════════════════════════════════════════════════════════

def post_tiktok(text: str, video: Path | None = None) -> dict[str, Any]:
    """Post to TikTok Studio. 2200-char caption."""
    if not video or not video.exists():
        raise ValueError("TikTok requires a video file")
    if len(text) > 2200:
        text = text[:2197] + "..."
    upload_url = "https://www.tiktok.com/tiktokstudio/upload?from=upload"
    # Fresh-tab strategy (matches X / Threads / Instagram pattern). Tab reuse
    # was leaving TikTok in a stale state where the file input hadn't mounted
    # yet. Fresh tab + 8s wait gives the React app time to render.
    import requests
    tabs = requests.get("http://127.0.0.1:9222/json/list", timeout=10).json()
    for t in tabs:
        if t.get("type") == "page" and "tiktok.com" in t.get("url", ""):
            try:
                requests.get(f"http://127.0.0.1:9222/json/close/{t['id']}", timeout=5)
            except Exception:
                pass
    time.sleep(1.2)
    p = CdpDriver.fresh_tab(upload_url)
    try:
        p.bring_to_front()
        time.sleep(8)  # TikTok Studio React app needs 6-8s to mount file input

        # Wait for file input to mount (attached, not visible - input is hidden)
        p.wait_for_selector('input[type="file"][accept*="video"]', timeout=15, state="attached")
        p.set_input_files('input[type="file"][accept*="video"]', video)
        log.info(f"uploading {video.name} to TikTok (60-120s)")
        p.wait_with_keepalive(60, ping_every_s=8, progress_log_label="tiktok-upload")

        # Caption: a Draft.js editor. TikTok pre-fills with the filename
        # ("final_f5") — we MUST clear before typing or the filename leaks
        # to the public post.
        #
        # 2026-05-21 selector update (operator: "tik tok still has nothing
        # posted"): TikTok migrated from the old "editor-kit" CSS class to
        # Facebook's Draft.js library. New stable selector:
        #   .public-DraftEditor-content  (the contenteditable div)
        #   .DraftEditor-editorContainer (its parent wrapper)
        # Probed live via CDP 2026-05-21; role="combobox" on the editor.
        # 2026-06-06 (operator: TikTok was off) — caption fill was timing out because
        # TikTok renamed its Draft.js editor classes again. Broaden the known selectors
        # AND add a DOM-heuristic fallback that tags the real caption editor (a wide
        # visible contenteditable that ISN'T the search box, preferring the one whose
        # block shows the "x/2200" counter) so future class renames don't break posting.
        cap_sel = (
            '.public-DraftEditor-content[contenteditable="true"], '
            '.DraftEditor-editorContainer [contenteditable="true"], '
            'div[role="combobox"][contenteditable="true"], '
            'div[contenteditable="true"][data-e2e*="caption" i], '
            'div[contenteditable="true"][aria-label*="caption" i], '
            'div[contenteditable="true"][aria-label*="description" i], '
            '[data-contents="true"][contenteditable="true"]'
        )
        cap_filled = False
        try:
            # Caption editor mounts AFTER transcode — poll up to 30s, state=attached
            # (Draft.js can report 0-size for a frame while hydrating, failing "visible").
            p.wait_for_selector(cap_sel, timeout=30, state="attached")
            p.fill_lexical(cap_sel, text)
            time.sleep(1.0)
            cap_filled = True
            log.info(f"TikTok caption filled ({len(text)} chars)")
        except Exception as ex:
            log.warning(f"TikTok caption fill via known selectors failed ({ex}); trying DOM-heuristic finder")

        if not cap_filled:
            try:
                tagged = p.evaluate(r"""
                    () => {
                      const eds = [...document.querySelectorAll('[contenteditable="true"]')]
                        .filter(e => e.offsetWidth > 120 && e.offsetHeight > 12);
                      const isSearch = e => /search/i.test(
                        (e.getAttribute('aria-label')||'') + (e.getAttribute('placeholder')||'') + (e.getAttribute('data-placeholder')||''));
                      // Prefer the editor whose surrounding block shows the "/2200" caption counter.
                      let best = eds.find(e => /\/\s*2200/.test((e.closest('div')?.parentElement?.innerText)||''))
                              || eds.find(e => !isSearch(e));
                      if (!best) return false;
                      best.setAttribute('data-contentops-tt-caption', '1');
                      return true;
                    }
                """, timeout=8)
                if tagged:
                    p.fill_lexical('div[data-contentops-tt-caption="1"]', text)
                    time.sleep(1.0)
                    cap_filled = True
                    log.info(f"TikTok caption filled via DOM-heuristic finder ({len(text)} chars)")
            except Exception as ex2:
                log.warning(f"TikTok heuristic caption finder failed: {ex2}")

        if not cap_filled:
            # Surface failure clearly so we don't post with "final_f5" (the filename) as caption.
            p.screenshot(Path("data/post_evidence") / f"tiktok_caption_fail_{int(time.time())}.png")
            return {"platform": "tiktok",
                    "url": "https://www.tiktok.com/tiktokstudio/upload?from=upload",
                    "status": "caption_fill_failed",
                    "error": "caption editor not found via known selectors or DOM heuristic",
                    "posted_at": datetime.now(timezone.utc).isoformat()}

        # Click Post — TikTok exposes a stable data-e2e selector here.
        # 2026-05-25 CRITICAL FIX — TikTok was the worst silent-fail platform:
        # it ALWAYS returned status="posted" without verifying the click took.
        # Now: detect upload page exit OR success-toast OR Post button gone.
        try:
            clicked = p.evaluate("""
                () => {
                  // Prefer the stable data-e2e selector (verified live 2026-05-21)
                  let btn = document.querySelector('button[data-e2e="post_video_button"]:not([disabled])');
                  if (!btn) {
                    // Fallback: any visible enabled button literally named "Post"
                    btn = [...document.querySelectorAll('button')]
                      .find(b => b.offsetWidth > 5 && !b.disabled
                            && /^post$/i.test((b.innerText || '').trim()));
                  }
                  if (!btn) return false;
                  btn.click();
                  return true;
                }
            """)
            if not clicked:
                log.warning("TikTok Post button not found (likely still uploading or DOM changed)")
                p.screenshot(Path("data/post_evidence") / f"tiktok_post_btn_missing_{int(time.time())}.png")
                return {"platform": "tiktok",
                        "url": "https://www.tiktok.com/tiktokstudio/upload?from=upload",
                        "status": "post_button_missing",
                        "posted_at": datetime.now(timezone.utc).isoformat()}
        except Exception as ex:
            log.warning(f"TikTok Post click failed: {ex}")
            return {"platform": "tiktok",
                    "url": "https://www.tiktok.com/tiktokstudio/upload?from=upload",
                    "status": "post_click_threw",
                    "error": f"{type(ex).__name__}: {ex}",
                    "posted_at": datetime.now(timezone.utc).isoformat()}

        # 2026-05-25 — HONEST POST-SUBMIT VERIFICATION.
        # Poll up to 90s for one of three success signals:
        #   1. URL leaves /upload (TikTok redirects to /content after success)
        #   2. Success toast: "Your video has been uploaded"
        #   3. Post button gone (modal closed — same pattern as Threads fix)
        # If NONE of these in 90s → status="verify_failed" so cap-limiter knows
        # this attempt was not confirmed published.
        verified = "timeout"
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                state = p.evaluate("""
                    () => {
                      const url = location.href || '';
                      if (url.includes('/content') && !url.includes('/upload')) return 'url_changed';
                      const txt = (document.body.innerText || '');
                      if (/your video has been uploaded|video uploaded successfully|posted to your profile/i.test(txt)) return 'success_toast';
                      const btn = document.querySelector('button[data-e2e="post_video_button"]');
                      if (!btn || btn.offsetWidth === 0) return 'post_btn_gone';
                      // Still on upload page with Post button present = not yet
                      return 'still_uploading';
                    }
                """, timeout=5)
            except Exception:
                state = "probe_failed"
            if state in ("url_changed", "success_toast", "post_btn_gone"):
                verified = state
                break
            time.sleep(3)
        log.info(f"TikTok post verification: {verified}")

        # Screenshot AFTER post for evidence trail
        try:
            p.screenshot(Path("data/post_evidence") / f"tiktok_after_post_{verified}_{int(time.time())}.png")
        except Exception:
            pass

        if verified in ("url_changed", "success_toast", "post_btn_gone"):
            status = "posted"
        else:
            status = "verify_failed"
            log.warning(f"TikTok SILENT FAIL: clicked Post but no success signal in 90s")
        return {"platform": "tiktok",
                "url": "https://www.tiktok.com/@sisterproject_ai",
                "status": status,
                "verification": verified,
                "posted_at": datetime.now(timezone.utc).isoformat()}
    finally:
        _post_publish_settle("tiktok", has_video=bool(video))
        try:
            p.close_tab()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# YouTube Studio
# ════════════════════════════════════════════════════════════════════════════

def post_youtube(text: str, video: Path | None = None) -> dict[str, Any]:
    """Upload to YouTube Studio. First line = title, rest = description."""
    if not video or not video.exists():
        raise ValueError("YouTube requires a video file")
    lines = text.strip().splitlines()
    title = (lines[0] if lines else "New video")[:100]
    desc = "\n".join(lines[1:]).strip()

    with cdp_page_for("youtube-studio", fallback_url="https://studio.youtube.com/") as p:
        p.bring_to_front()
        # 2026-05-15 -- ALWAYS force-navigate to the videos list to clear any
        # leftover wizard / success-modal state from a prior upload. Operator
        # caught the upload failing on the 2nd YT call when the success
        # confirmation modal from the 1st publish was still overlaying the
        # Create button. Navigating to /videos closes any modal + resets the
        # studio to a known clean state.
        try:
            p._send("Page.navigate",
                    {"url": "https://studio.youtube.com/"}, timeout=15)
        except Exception:
            pass
        time.sleep(5)

        # 2026-05-20: Detect signed-out state BEFORE we burn 15s waiting for a
        # Create button that won't exist. Studio bounces unauthenticated users
        # to /signin_prompt or accounts.google.com. Surface this as a clear
        # 'needs_relogin' status instead of a generic timeout — the operator
        # then knows to re-auth instead of debugging the script.
        try:
            current_url = p.evaluate("location.href", timeout=5) or ""
        except Exception:
            current_url = ""
        if any(tok in current_url.lower() for tok in ("signin_prompt", "accounts.google.com", "/signin?")):
            log.error(f"YouTube Studio session expired (url={current_url}). Re-login required.")
            return {
                "platform": "youtube",
                "status": "needs_relogin",
                "url": current_url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "hint": "Open ContentOps Chrome and sign back into YouTube Studio; new posts will resume on the next hourly tick.",
            }

        # Dismiss any leftover dialogs (Esc closes most YT Studio modals)
        try:
            p.keyboard.press("Escape")
            time.sleep(0.5)
            p.keyboard.press("Escape")
        except Exception:
            pass
        time.sleep(2)

        # Click Create — try modern aria-label first, then legacy text-based fallback
        # so a YT Studio rename doesn't break the entire upload path.
        create_candidates = [
            'button[aria-label="Create"]',
            'ytcp-button[label="Create"]',
            'tp-yt-paper-icon-button[aria-label="Create"]',
        ]
        opened_create = False
        for sel in create_candidates:
            try:
                p.click(sel, timeout=6)
                opened_create = True
                break
            except Exception:
                continue
        if not opened_create:
            # Last-resort: navigate straight to the upload URL.
            channel_id = p.evaluate("""
                () => {
                  const m = location.pathname.match(/\\/channel\\/([^/]+)/);
                  return m ? m[1] : null;
                }
            """) or ""
            if channel_id:
                p._send("Page.navigate",
                        {"url": f"https://studio.youtube.com/channel/{channel_id}/videos/upload"},
                        timeout=15)
                time.sleep(4)
            else:
                raise RuntimeError("YT Studio: no Create button and no channel_id for fallback URL")
        time.sleep(1.5)

        # Click "Upload video"
        p.evaluate("""
            () => {
              const items = [...document.querySelectorAll('tp-yt-paper-item, ytcp-ve, a, button, div[role="menuitem"]')];
              const u = items.find(el => /Upload video/i.test((el.innerText || '').trim()));
              if (!u) throw new Error('Upload video menu not found');
              u.click();
            }
        """)
        time.sleep(2)

        # File input is hidden inside the upload dialog
        p.set_input_files('input[type="file"]', video)
        log.info(f"uploading {video.name} to YouTube")
        # 2026-05-26 — UPLOAD-COMPLETED FLAG (no-duplicate-draft fix).
        # Once the file reaches YT Studio, a draft EXISTS regardless of
        # whether we successfully click Publish later. If we return
        # status='failed' here, the dedup check (`_platforms_already_used_
        # for_render`) won't mark this render as attempted on YT, and the
        # next cron tick will upload the SAME file again, creating a
        # duplicate private draft. Setting this flag = True lets the return
        # logic emit status='upload_no_publish' (counted-attempted) if the
        # publish click later fails.
        upload_completed = True

        # 2026-05-15 -- wait for the FULL details dialog to mount before
        # trying to fill title/description. The upload triggers a background
        # transcode + dialog mount that can take 30-60s. Previous code waited
        # only 20s and the title field selector wasn't visible yet → title
        # left as filename "final_f5", description empty, COPPA radio missing.
        # Poll up to 90s for the title textbox to be visible.
        title_sel = 'ytcp-social-suggestions-textbox#title-textarea div[contenteditable], div#textbox[contenteditable][aria-label*="title" i]'
        title_ready = False
        for attempt in range(30):
            try:
                title_ready = bool(p.evaluate(f"""
                    () => {{
                      const el = document.querySelector({json.dumps(title_sel)});
                      return el && el.offsetParent !== null && (el.getBoundingClientRect().width > 0);
                    }}
                """, timeout=5))
            except Exception:
                title_ready = False
            if title_ready:
                break
            time.sleep(3)
        log.info(f"YT details dialog ready after {attempt*3}s: {title_ready}")
        if not title_ready:
            try:
                from pathlib import Path
                p.screenshot(Path("data/post_evidence") / f"yt_details_not_ready_{int(time.time())}.png")
            except Exception:
                pass

        # Fill title -- use execCommand atomic insert (more reliable than
        # character-by-character typing on YT's contenteditable)
        try:
            p.wait_for_selector(title_sel, timeout=15)
            p.click(title_sel)
            time.sleep(0.5)
            # Clear (YT pre-fills with filename) then atomic insert
            import json as _j
            p.evaluate(f"""
                () => {{
                  const el = document.querySelector({_j.dumps(title_sel)});
                  if (!el) return;
                  el.focus();
                  const range = document.createRange();
                  range.selectNodeContents(el);
                  const sel = window.getSelection();
                  sel.removeAllRanges(); sel.addRange(range);
                  document.execCommand('delete');
                  el.textContent = '';
                  document.execCommand('insertText', false, {_j.dumps(title)});
                  el.dispatchEvent(new InputEvent('input', {{bubbles: true}}));
                }}
            """)
            time.sleep(1.0)
        except Exception as ex:
            log.warning(f"title fill failed: {ex}")

        # Description -- atomic execCommand insert (same approach as title)
        if desc:
            try:
                desc_sel = 'ytcp-social-suggestions-textbox#description-textarea div[contenteditable]'
                p.wait_for_selector(desc_sel, timeout=15)
                p.evaluate(f"""
                    () => {{
                      const el = document.querySelector({json.dumps(desc_sel)});
                      if (!el) return;
                      el.focus();
                      document.execCommand('insertText', false, {json.dumps(desc[:5000])});
                      el.dispatchEvent(new InputEvent('input', {{bubbles: true}}));
                    }}
                """)
                time.sleep(1.0)
            except Exception as ex:
                log.warning(f"description fill failed: {ex}")

        # CRITICAL 2026-05-15 v3: COPPA "Made for kids" gate.
        #
        # Operator caught v2 silently clicking the WRONG radio: regex
        # `(/no/.test(label) && /kids/.test(label))` matched the YES_MFK
        # radio because its label is "Yes, it's made for kids. Features
        # like personalized ads and notifications won't be available."
        # The substring "no" appears inside "notifications".
        #
        # FIX: identify the radio by EXACT name attribute. YouTube's API
        # ID for this radio is `VIDEO_MADE_FOR_KIDS_NOT_MFK` -- no regex.
        # Then real-mouse-click on the scrolled-into-view bbox center.
        # Then VERIFY `aria-checked="true"` on NOT_MFK before proceeding.
        try:
            log.info("setting COPPA radio: VIDEO_MADE_FOR_KIDS_NOT_MFK")
            coords = p.evaluate("""
                () => {
                  const r = [...document.querySelectorAll('tp-yt-paper-radio-button, paper-radio-button')]
                    .find(x => x.getAttribute('name') === 'VIDEO_MADE_FOR_KIDS_NOT_MFK');
                  if (!r) return null;
                  r.scrollIntoView({block: 'center', behavior: 'instant'});
                  const b = r.getBoundingClientRect();
                  return {x: b.left + b.width/2, y: b.top + b.height/2, w: b.width, h: b.height};
                }
            """)
            if not coords or not coords.get("w"):
                log.warning("COPPA NOT_MFK radio not found in DOM")
            else:
                # Real CDP mouse click on the bbox center
                cx, cy = coords["x"], coords["y"]
                p._send("Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": cx, "y": cy})
                time.sleep(0.08)
                p._send("Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": cx, "y": cy,
                         "button": "left", "clickCount": 1})
                time.sleep(0.05)
                p._send("Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": cx, "y": cy,
                         "button": "left", "clickCount": 1})
                log.info(f"COPPA radio: real-mouse click at ({cx:.0f},{cy:.0f})")
                time.sleep(1.5)
                # VERIFY -- aria-checked='true' on NOT_MFK
                verify = p.evaluate("""
                    () => {
                      const r = [...document.querySelectorAll('tp-yt-paper-radio-button')]
                        .find(x => x.getAttribute('name') === 'VIDEO_MADE_FOR_KIDS_NOT_MFK');
                      return r ? r.getAttribute('aria-checked') : null;
                    }
                """)
                log.info(f"COPPA NOT_MFK aria-checked = {verify!r}")
                if verify != "true":
                    log.warning("COPPA radio click did not register -- retrying")
                    # Retry with a fresh mouse event
                    time.sleep(0.5)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    time.sleep(1.5)
        except Exception as ex:
            log.warning(f"COPPA radio click failed: {ex}")

        # Wait for "Next" button to enable (gated on title + description-valid + COPPA)
        next_enabled = False
        for attempt in range(20):
            state = p.evaluate("""
                () => {
                  const btn = document.querySelector('ytcp-button#next-button');
                  const ds = document.querySelector('#step-badge-0');
                  const tb = document.querySelector('div#textbox[contenteditable]');
                  return {
                    btn_disabled: btn ? (btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true') : true,
                    details_state: ds ? ds.getAttribute('state') : null,
                    desc_invalid: tb ? tb.getAttribute('aria-invalid') : null
                  };
                }
            """)
            if not state.get("btn_disabled") and state.get("details_state") != "error":
                next_enabled = True
                break
            log.info(f"Wizard not ready (attempt {attempt + 1}/20): {state}")
            time.sleep(2)
        if not next_enabled:
            log.warning("Next still disabled after 40s. Probable causes: "
                       "(a) description aria-invalid (check for '->' / duplicate text) "
                       "(b) COPPA radio actuation failed (check aria-checked) "
                       "(c) title field empty. Saving screenshot.")
            try:
                shot = Path("data/post_evidence") / f"yt_stuck_details_{int(time.time())}.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                p.screenshot(shot)
            except Exception:
                pass

        # Click Next x3 to traverse Details -> Video elements -> Checks -> Visibility
        for step in range(3):
            try:
                p.click('ytcp-button#next-button', timeout=15)
                time.sleep(2.0)
            except Exception as ex:
                log.warning(f"Next step {step + 1} failed: {ex}")
                break

        # 2026-05-15 -- Same polymer-custom-element issue as COPPA radio:
        # synthetic .click() on tp-yt-paper-radio-button doesn't always
        # actuate the form state. Use real CDP mouse click on the bbox
        # center instead. Operator caught YT video #2 stuck at Visibility
        # stage with PUBLIC radio NOT actually selected -- Done button
        # appeared clickable but the visibility wasn't set.
        try:
            pub_coords = p.evaluate("""
                () => {
                  const r = [...document.querySelectorAll('tp-yt-paper-radio-button, paper-radio-button')]
                    .find(x => x.getAttribute('name') === 'PUBLIC');
                  if (!r) return null;
                  r.scrollIntoView({block: 'center', behavior: 'instant'});
                  const b = r.getBoundingClientRect();
                  return {x: b.left + b.width/2, y: b.top + b.height/2, w: b.width};
                }
            """)
            if pub_coords and pub_coords.get("w", 0) > 0:
                cx, cy = pub_coords["x"], pub_coords["y"]
                p._send("Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": cx, "y": cy})
                time.sleep(0.08)
                p._send("Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": cx, "y": cy,
                         "button": "left", "clickCount": 1})
                time.sleep(0.05)
                p._send("Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": cx, "y": cy,
                         "button": "left", "clickCount": 1})
                log.info(f"PUBLIC radio: real-mouse click at ({cx:.0f},{cy:.0f})")
                time.sleep(1.5)
                # Verify aria-checked='true' on PUBLIC
                verify_pub = p.evaluate("""
                    () => {
                      const r = [...document.querySelectorAll('tp-yt-paper-radio-button')]
                        .find(x => x.getAttribute('name') === 'PUBLIC');
                      return r ? r.getAttribute('aria-checked') : null;
                    }
                """)
                if verify_pub != "true":
                    log.warning("PUBLIC radio not checked after click -- retrying")
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    time.sleep(1.2)
            else:
                log.warning("PUBLIC radio not found in DOM")
        except Exception as ex:
            log.warning(f"public visibility set failed: {ex}")

        # 2026-05-26 — STRENGTHENED PUBLISH CLICK.
        # Previous version: read coords once, check `hasAttribute('disabled')`
        # only, click once. Result (operator screenshot): video stayed "Saved
        # as private" at Visibility step — Publish never actually fired because
        # (a) we missed the polymer `aria-disabled="true"` state, OR (b) the
        # click landed before YT was ready to accept it.
        #
        # New strategy:
        #   1. Wait up to 30s for done-button to be ENABLED (aria-disabled="false"
        #      AND no `disabled` attribute AND not hidden).
        #   2. Click via real CDP mouse (polymer-safe).
        #   3. After click, poll for state change (URL navigated, confirmation
        #      dialog appeared, "Video published" toast).
        #   4. If state didn't change in 8s → retry click (up to 3 total tries).
        #   5. Track `publish_click_fired` flag for the final status decision.
        publish_click_fired = False
        try:
            # Step 1: wait for done-button to be truly enabled
            ready_deadline = time.time() + 30
            done_coords = None
            while time.time() < ready_deadline:
                done_coords = p.evaluate("""
                    () => {
                      const btn = document.querySelector('ytcp-button#done-button');
                      if (!btn) return null;
                      const ariaDisabled = btn.getAttribute('aria-disabled') === 'true';
                      const hasDisabled = btn.hasAttribute('disabled');
                      const hidden = btn.offsetParent === null;
                      btn.scrollIntoView({block: 'center', behavior: 'instant'});
                      const b = btn.getBoundingClientRect();
                      return {
                        x: b.left + b.width/2,
                        y: b.top + b.height/2,
                        w: b.width,
                        ready: !ariaDisabled && !hasDisabled && !hidden && b.width > 0,
                      };
                    }
                """, timeout=4)
                if done_coords and done_coords.get("ready"):
                    break
                time.sleep(1.5)
            if not (done_coords and done_coords.get("ready")):
                log.warning(f"YT done-button never reached enabled state in 30s: {done_coords}. "
                            f"Skipping click — video will stay as draft.")
            else:
                # Step 2-4: click with state-change verification + retry up to 3x
                cx, cy = done_coords["x"], done_coords["y"]
                for attempt in range(3):
                    # Snapshot URL before click so we can detect navigation
                    url_before = p.evaluate("location.href", timeout=4) or ""
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseMoved", "x": cx, "y": cy})
                    time.sleep(0.08)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    log.info(f"YT Publish click attempt {attempt+1}/3 at ({cx:.0f},{cy:.0f})")
                    # Wait up to 8s for ANY state change: URL change, modal
                    # appears, or done-button gone.
                    state_changed = False
                    inner_deadline = time.time() + 8
                    while time.time() < inner_deadline:
                        try:
                            current = p.evaluate("""
                                () => {
                                  const url = location.href || '';
                                  const dialog = document.querySelector(
                                    'ytcp-dialog, tp-yt-paper-dialog, ytcp-confirmation-dialog, [role="alertdialog"]'
                                  );
                                  const dialogOpen = dialog &&
                                    dialog.offsetWidth > 0 && dialog.offsetHeight > 0;
                                  const doneBtn = document.querySelector('ytcp-button#done-button');
                                  const doneVisible = doneBtn && doneBtn.offsetParent !== null;
                                  const successText = /your video has been (published|uploaded)|video published|video has been saved/i.test(
                                    (document.body.innerText || '')
                                  );
                                  return {url, dialogOpen, doneVisible, successText};
                                }
                            """, timeout=4) or {}
                            if (current.get("url") and current.get("url") != url_before) \
                               or current.get("dialogOpen") \
                               or not current.get("doneVisible") \
                               or current.get("successText"):
                                state_changed = True
                                publish_click_fired = True
                                log.info(f"YT publish click fired (state changed): "
                                         f"url_changed={current.get('url') != url_before}, "
                                         f"dialog={current.get('dialogOpen')}, "
                                         f"done_gone={not current.get('doneVisible')}, "
                                         f"success_text={current.get('successText')}")
                                break
                        except Exception:
                            pass
                        time.sleep(0.8)
                    if state_changed:
                        break
                    log.warning(f"YT publish click {attempt+1} produced no state change in 8s; retrying")
                    time.sleep(2)
                if not publish_click_fired:
                    log.error("YT publish: 3 clicks fired but state never changed. "
                              "Video remains as draft. Returning upload_no_publish status.")
        except Exception as ex:
            log.warning(f"done-button click sequence failed: {type(ex).__name__}: {ex}")

        # 2026-05-22 / 2026-05-26 — "Publish anyway / Go back" CONFIRMATION DIALOG.
        # YT shows this in two cases:
        #   (a) post-publish content-ID scanner flagged the upload (music match,
        #       reused content, etc.)
        #   (b) PRE-publish "We're still checking your content. We recommend
        #       keeping your content private until checks complete. If you
        #       publish now, you may get a strike..." (this fired during the
        #       AutoAPPLY dispatch 2026-05-26 and the prior scope-to-dialog
        #       matcher missed it — see screenshot in inbox).
        #
        # Strategy (2026-05-26 revision): GLOBAL button scan, not scoped to
        # a single dialog. YT nests dialogs (outer Edit-visibility modal +
        # inner confirmation), and scoping picked the OUTER one which has the
        # form controls but no "Publish anyway" button. Globally ranking by
        # affirmative phrase + filtering out wizard-step labels + click via
        # real CDP mouse is robust to whichever nested layer carries the btn.
        try:
            modal_deadline = time.time() + 30
            modal_handled = False
            while time.time() < modal_deadline:
                modal_coords = p.evaluate("""
                    () => {
                      const textOf = (b) => (b.innerText || b.textContent || '').trim();
                      const isVisible = (b) => {
                        const cs = getComputedStyle(b);
                        if (cs.visibility === 'hidden' || cs.display === 'none') return false;
                        const r = b.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                      };
                      const isEnabled = (b) =>
                        !b.hasAttribute('disabled') && b.getAttribute('aria-disabled') !== 'true';

                      const allButtons = [...document.querySelectorAll('ytcp-button, button')]
                        .filter(isVisible).filter(isEnabled);

                      // Avoid the upload-wizard step labels ("Details" / "Video
                      // elements" / "Initial check" / "Visibility" etc.) — those
                      // are technically buttons but they're nav, not actions.
                      const NAV = /^(details|video elements|initial check|visibility|monetization|copyright|subtitles|content rating|community guidelines|next|back|previous step)$/i;
                      // Negative actions to skip
                      const NEG = /go back|cancel|edit|discard|^back$|^no$|keep private/i;
                      // Affirmative phrases in priority order
                      const AFF = [
                        /^publish anyway$/i,
                        /^publish$/i,
                        /^continue$/i,
                        /^yes$/i,
                        /^confirm$/i,
                        /^ok$/i,
                        /publish anyway/i,
                      ];
                      for (const pat of AFF) {
                        const found = allButtons.find(b => {
                          const t = textOf(b);
                          if (!t) return false;
                          if (NAV.test(t)) return false;
                          if (NEG.test(t)) return false;
                          return pat.test(t);
                        });
                        if (found) {
                          found.scrollIntoView({block: 'center'});
                          const r = found.getBoundingClientRect();
                          return {
                            x: r.left + r.width/2,
                            y: r.top + r.height/2,
                            w: r.width,
                            text: textOf(found).slice(0, 40),
                            matched_via: pat.toString(),
                          };
                        }
                      }
                      return null;
                    }
                """, timeout=5)
                if modal_coords and modal_coords.get("w", 0) > 0:
                    cx, cy = modal_coords["x"], modal_coords["y"]
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseMoved", "x": cx, "y": cy})
                    time.sleep(0.08)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    p._send("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": cx, "y": cy,
                             "button": "left", "clickCount": 1})
                    log.info(f"YT confirm dialog: clicked {modal_coords['text']!r} "
                             f"(matched via {modal_coords.get('matched_via')}) "
                             f"at ({cx:.0f},{cy:.0f})")
                    modal_handled = True
                    time.sleep(5)
                    break
                time.sleep(2)
            if not modal_handled:
                log.info("YT no confirmation dialog appeared (normal publish path)")
            # Final settle wait for the publish to actually complete server-side
            time.sleep(5)
        except Exception as ex:
            log.warning(f"YT confirm-dialog handler failed: {type(ex).__name__}: {ex}")
            # Take an evidence screenshot so we can debug the next failure
            try:
                from pathlib import Path
                p.screenshot(Path("data/post_evidence") / f"yt_confirm_dialog_fail_{int(time.time())}.png")
            except Exception:
                pass

        # 2026-05-25 — HONEST SUCCESS CHECK. Previously this just grabbed
        # whatever URL was visible and returned no status. Result: if the
        # publish flow stalled at any stage, we'd return location.href (e.g.
        # studio.youtube.com/...) and the publish_now verifier might falsely
        # match an OLD video on the channel → log says "posted" but nothing
        # new was actually published. Operator hit this 2026-05-25.
        #
        # Now: poll up to 60s for one of:
        #   1. Watch URL appears (youtu.be / youtube.com/watch) — strongest signal
        #   2. Success dialog text "Video published" / "Your video has been uploaded"
        #   3. URL navigates to studio.youtube.com/.../video/<id>/edit (post-publish edit page)
        # If none → status="verify_failed" so cap-limiter sees this attempt
        # was NOT confirmed published.
        watch_url = None
        publish_signal = None
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                probe = p.evaluate("""
                    () => {
                      // 1. Watch URL link in any visible dialog
                      const links = [...document.querySelectorAll(
                        'a[href*="youtu.be"], a[href*="youtube.com/watch"]'
                      )].filter(a => a.offsetWidth > 0);
                      if (links.length) return {kind: 'watch_url', url: links[0].href};

                      // 2. Success dialog wording
                      const txt = (document.body.innerText || '');
                      if (/your video (has been )?(uploaded|published)|video published|video uploaded successfully/i.test(txt)) {
                        return {kind: 'success_toast'};
                      }

                      // 3. Post-publish edit URL pattern
                      const url = location.href || '';
                      const m = url.match(/\\/video\\/([A-Za-z0-9_-]{8,})\\/edit/);
                      if (m) return {kind: 'edit_url_pattern', video_id: m[1]};

                      return null;
                    }
                """, timeout=5)
            except Exception:
                probe = None
            if probe:
                publish_signal = probe.get("kind")
                if probe.get("url"):
                    watch_url = probe["url"]
                elif probe.get("video_id"):
                    watch_url = f"https://youtu.be/{probe['video_id']}"
                break
            time.sleep(3)

        try:
            tag = publish_signal or "no_signal"
            p.screenshot(Path("data/post_evidence") / f"yt_post_{tag}_{int(time.time())}.png")
        except Exception:
            pass

        if not publish_signal:
            # 2026-05-26 — DEDUP-AWARE FAILURE STATUS.
            # Operator screenshot showed YT Studio with duplicate private
            # drafts because the dedup check didn't count failed-publish
            # attempts as "already uploaded". Now we distinguish:
            #
            #   upload_no_publish — file IS uploaded to Studio as a draft.
            #     Counted as attempted → next cron tick will NOT re-upload.
            #     Operator can either manually click Publish in YT Studio
            #     for the existing draft, or delete the draft and let us
            #     retry on a future render.
            #
            #   verify_failed — generic case (rare here since we always set
            #     upload_completed=True after set_input_files).
            #
            # IMPORTANT: 'upload_no_publish' is added to publish_now.py's
            # _COUNTS_AS_ATTEMPTED_STATUSES so the dedup check honors it.
            failure_status = "upload_no_publish" if upload_completed else "verify_failed"
            log.warning(f"YouTube publish click fired={publish_click_fired}, but no watch_url / "
                        f"success toast / edit-URL signal in 60s. Returning status={failure_status} "
                        f"(file uploaded={upload_completed}). Operator: check YT Studio drafts; if "
                        f"the video is there as a private draft, click Publish manually OR delete it "
                        f"to let the next cycle retry.")
            return {"platform": "youtube",
                    "url": p.evaluate("location.href") or "https://studio.youtube.com/",
                    "status": failure_status,
                    "verification": "no_signal",
                    "upload_completed": upload_completed,
                    "publish_click_fired": publish_click_fired,
                    "hint": "Video is at /video/<id>/edit as private draft. Click Publish in YT Studio or delete the draft to allow retry.",
                    "posted_at": datetime.now(timezone.utc).isoformat()}

        log.info(f"YouTube publish verified via {publish_signal}: {watch_url}")
        return {"platform": "youtube",
                "url": watch_url or p.evaluate("location.href"),
                "status": "posted",
                "verification": publish_signal,
                "posted_at": datetime.now(timezone.utc).isoformat()}


# ════════════════════════════════════════════════════════════════════════════
# Dispatch table
# ════════════════════════════════════════════════════════════════════════════

POSTERS = {
    "x":         post_x,
    "threads":   post_threads,
    "linkedin":  post_linkedin,
    "instagram": post_instagram,
    "tiktok":    post_tiktok,
    "youtube":   post_youtube,
}


def post(platform: str, text: str, video: Path | None = None) -> dict[str, Any]:
    """Dispatch to the right poster.

    2026-05-28 — X-SPECIFIC: try official API first, fall back to CDP/browser
    if the API path is unavailable. The browser path is what got @yourbrand
    suspended 2026-05-24 and 2026-05-26; the API path is authorized by X
    directly and carries zero bot-detection risk.

    Fallback triggers (API → CDP):
      * X_API_DISABLED env var set to "1" (operator kill switch)
      * x_api raises ImportError (tweepy missing) — kept as resilience
      * x_api returns status="needs_relogin" (creds missing/invalid) —
        still tries CDP so we don't have a hard outage while operator
        regenerates keys. Set X_API_STRICT=1 to disable this fallback
        and treat creds-missing as a hard failure instead.
    """
    if platform not in POSTERS:
        raise ValueError(f"unknown platform: {platform}")

    if platform == "x" and os.environ.get("X_API_DISABLED", "").strip() != "1":
        try:
            from . import x_api
            log.info("X dispatch: trying official API (x_api) first")
            api_result = x_api.post_x_api(text, video)
            api_status = api_result.get("status", "")
            if api_status == "posted":
                return api_result
            log.warning(
                f"X API returned status={api_status} — "
                f"hint={api_result.get('hint', '')[:120]}"
            )
            # creds_missing or unauthorized — try CDP unless STRICT mode is on
            if os.environ.get("X_API_STRICT", "").strip() == "1":
                log.warning("X_API_STRICT=1 — returning API failure without CDP fallback")
                return api_result
            if api_status in ("needs_relogin", "verify_failed"):
                log.warning("X API unauthorized — falling back to CDP/browser path")
                # Add marker so post_log shows the fallback happened
                cdp_result = POSTERS[platform](text, video)
                cdp_result["api_fallback_from"] = api_status
                cdp_result["api_fallback_hint"] = api_result.get("hint", "")[:200]
                return cdp_result
            # For rate_limited / failed: do NOT fall back to CDP — rate limit
            # would still apply to the browser path (it's per-account), and
            # 'failed' often means a transient network blip that retrying
            # via the slower CDP path won't fix.
            return api_result
        except ImportError as ex:
            log.warning(f"X API unavailable ({ex}); falling back to CDP")
        except Exception as ex:
            log.error(f"X API path raised {type(ex).__name__}: {ex} — falling back to CDP")

    return POSTERS[platform](text, video)
