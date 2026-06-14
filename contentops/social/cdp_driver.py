"""Raw Chrome DevTools Protocol driver - bypasses Playwright entirely.

WHY THIS EXISTS:
  Playwright's connect_over_cdp does an aggressive Target.setAutoAttach flatten
  on attach, which hangs indefinitely against a Chrome that has many service
  workers / blob workers / iframes (especially TikTok Studio's editor workers
  and LinkedIn's blob workers). After ~1h of normal browsing the worker count
  pushes Playwright's CDP handshake into permanent timeout-loop territory.

  This driver implements the minimum CDP surface our puppeteers need, talking
  raw WebSocket to the page-level CDP target. No Target.setAutoAttach, no
  browser-level enumeration, no Playwright. It opens the websocket, sends the
  CDP method, waits for the matching response by id. That's it.

CONTRACT (matches the subset of Playwright Page we use across puppeteers):
  .url                          -> current URL (synchronous, cached on nav)
  .goto(url, timeout=...)        -> wait for Page.loadEventFired
  .evaluate(js)                  -> Runtime.evaluate, returns deserialized result
  .click(selector)               -> JS-driven click via Runtime.evaluate
  .type(selector, text)          -> per-char Input.dispatchKeyEvent with focus
  .fill(selector, text)          -> JS-set value + 'input' event
  .set_input_files(selector, paths) -> DOM.setFileInputFiles
  .wait_for_selector(sel, timeout) -> poll Runtime.evaluate until found
  .keyboard.press(key)           -> Input.dispatchKeyEvent
  .bring_to_front()              -> Page.bringToFront
  .close()                       -> Target.closeTarget (we usually DON'T close)

USAGE:
  driver = CdpDriver.for_platform("threads")   # finds the tab via /json/list
  driver.goto("https://www.threads.com/")
  driver.click('svg[aria-label="Create"]')
  driver.type('div[aria-label="..."]', "Hello world")
  driver.click('div[role="button"]:has-text("Post")')
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import requests
import websockets

log = logging.getLogger("contentops.social.cdp_driver")

# Platform → list of URL substrings used to identify "this is the platform's tab"
_PLATFORM_HINTS: dict[str, tuple[str, ...]] = {
    "x":              ("x.com", "twitter.com"),
    "instagram":      ("instagram.com",),
    "linkedin":       ("linkedin.com",),
    "tiktok":         ("tiktok.com",),
    "youtube-studio": ("studio.youtube.com",),
    "youtube":        ("youtube.com", "studio.youtube.com"),
    "threads":        ("threads.com", "threads.net"),
}


class _Keyboard:
    """Thin keyboard surface for the driver. Mirrors Playwright's page.keyboard."""

    def __init__(self, drv: "CdpDriver"):
        self._d = drv

    def press(self, key: str) -> None:
        # Translate single-char keys (a-z, 0-9) to KeyA/KeyB/Digit0/etc.
        code, key_code = _key_to_code(key)
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": key_code,
        })
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": key_code,
        })

    def ctrl_combo(self, key: str) -> None:
        """Send Ctrl+<key> as a single trusted KeyboardEvent.

        Examples:
            keyboard.ctrl_combo("a")  → Ctrl+A (select all)
            keyboard.ctrl_combo("c")  → Ctrl+C
            keyboard.ctrl_combo("v")  → Ctrl+V

        Pattern mirrors ctrl_enter(): keyDown Ctrl → keyDown key (with
        modifiers=2 so the page sees ctrlKey=true) → keyUp key → keyUp Ctrl.
        2026-05-26 added so post_x compose-clear can fire Ctrl+A reliably;
        previous code called keyboard.down/up which didn't exist on this class.
        """
        code, key_code = _key_to_code(key)
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": "Control", "code": "ControlLeft",
            "windowsVirtualKeyCode": 17, "modifiers": 2,
        })
        time.sleep(0.04)
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": key, "code": code,
            "windowsVirtualKeyCode": key_code, "modifiers": 2,
        })
        time.sleep(0.04)
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key, "code": code,
            "windowsVirtualKeyCode": key_code, "modifiers": 2,
        })
        time.sleep(0.04)
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": "Control", "code": "ControlLeft",
            "windowsVirtualKeyCode": 17, "modifiers": 0,
        })

    def ctrl_enter(self) -> None:
        """Send Ctrl+Enter -- X / Threads / LinkedIn / IG composer submit shortcut.

        CDP modifier flag 2 = Ctrl. We send:
          1. keyDown Control (so modifierState reads ctrl=true)
          2. keyDown Enter with modifiers=2 (the page sees an isTrusted KeyboardEvent
             with ctrlKey=true)
          3. keyUp Enter with modifiers=2
          4. keyUp Control
        This is the highest-trust submit path on every Lexical/React composer
        because keyboard handlers fire on the focused element, bypass overlay
        hit-testing, and don't depend on button-id selectors.
        """
        # keyDown Control
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": "Control", "code": "ControlLeft",
            "windowsVirtualKeyCode": 17, "modifiers": 2,
        })
        time.sleep(0.04)
        # keyDown Enter with Ctrl held
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": "Enter", "code": "Enter",
            "windowsVirtualKeyCode": 13, "modifiers": 2,
        })
        time.sleep(0.04)
        # keyUp Enter
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": "Enter", "code": "Enter",
            "windowsVirtualKeyCode": 13, "modifiers": 2,
        })
        time.sleep(0.04)
        # keyUp Control
        self._d._send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": "Control", "code": "ControlLeft",
            "windowsVirtualKeyCode": 17, "modifiers": 0,
        })

    def type(self, text: str, delay: float = 0.02) -> None:
        for ch in text:
            self._d._send("Input.insertText", {"text": ch})
            if delay:
                time.sleep(delay)

    def type_chars(self, text: str, delay: float = 0.03) -> None:
        """Like type() but sends keydown+char+keyup for each printable character.

        Use this when Input.insertText isn't enough (Lexical/Slate sometimes
        require the full keydown/char/keyup trio with the right key code).
        """
        for ch in text:
            # 'char' type fires a keypress event which triggers text input
            self._d._send("Input.dispatchKeyEvent", {
                "type": "keyDown",
                "text": ch,
                "unmodifiedText": ch,
                "key": ch,
            })
            self._d._send("Input.dispatchKeyEvent", {
                "type": "keyUp",
                "key": ch,
            })
            if delay:
                time.sleep(delay)


def _key_to_code(key: str) -> tuple[str, int]:
    """Map a Playwright-style key string to (code, windowsVirtualKeyCode)."""
    mapping = {
        "Enter":   ("Enter",       13),
        "Escape":  ("Escape",      27),
        "Tab":     ("Tab",          9),
        "Backspace":("Backspace",   8),
        "Delete":  ("Delete",      46),
        "ArrowUp": ("ArrowUp",     38),
        "ArrowDown":("ArrowDown",  40),
        "ArrowLeft":("ArrowLeft",  37),
        "ArrowRight":("ArrowRight",39),
        "Control+Enter": ("Enter", 13),  # we send the modifier separately below
    }
    if key in mapping:
        return mapping[key]
    if len(key) == 1:
        if key.isalpha():
            return (f"Key{key.upper()}", ord(key.upper()))
        if key.isdigit():
            return (f"Digit{key}", ord(key))
    return (key, 0)


class CdpDriver:
    """Minimal raw-CDP driver - one driver per Chrome tab."""

    __slots__ = ("_ws_url", "_ws", "_loop", "_id", "_target_id", "_url_cache", "keyboard")

    def __init__(self, ws_url: str, target_id: str):
        self._ws_url = ws_url
        self._target_id = target_id
        self._ws: websockets.sync.client.ClientConnection | None = None  # type: ignore[name-defined]
        self._id = 0
        self._url_cache: str = ""
        self.keyboard = _Keyboard(self)

    # ─── tab discovery ─────────────────────────────────────────────────────────
    @classmethod
    def fresh_tab(cls, url: str, port: int = 9222) -> "CdpDriver":
        """Open a brand-new tab at `url` and return a driver bound to it.

        Use this instead of `for_platform()` when a platform's anti-debug
        script (X, Threads, IG) has tainted the existing tab. Fresh tabs
        share the same profile (cookies / sessions) but get a clean CDP
        slate. Caller is responsible for closing the tab when done.
        """
        from urllib.parse import quote
        r = requests.put(f"http://127.0.0.1:{port}/json/new?{quote(url, safe='')}", timeout=10)
        tab = r.json()
        drv = cls(tab["webSocketDebuggerUrl"], tab.get("id", ""))
        drv._url_cache = tab.get("url", url)
        drv._open()
        return drv

    @classmethod
    def background_tab(cls, url: str, port: int = 9222) -> "CdpDriver":
        """Open a new tab WITHOUT bringing it to the foreground, and bind a driver.

        2026-05-29 — operator: scraping must run smoothly in the background and
        must NOT pop pages to the front / steal focus. Chrome's HTTP `/json/new`
        (used by fresh_tab) ALWAYS activates the new tab — that's the pop-up the
        operator sees. The CDP browser-level `Target.createTarget` accepts
        `background: true`, which creates the tab without activating it or
        raising the window. Combined with goto() (Page.navigate, which also does
        NOT focus) this gives fully silent background navigation.

        Caller MUST close via close_tab() when done so tabs don't accumulate.
        """
        from urllib.parse import urlparse  # noqa: F401 (kept for clarity)
        from websockets.sync.client import connect as _ws_connect

        ver = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=10).json()
        browser_ws = ver["webSocketDebuggerUrl"]
        target_id = None
        # ping_interval=None: CDP has its own protocol; the WS-client keepalive would
        # close the socket (1011) whenever a heavy page (TikTok/IG upload) blocks the
        # CDP thread >20s. 2026-06-06 — that drop was breaking TikTok posts + DOM probes.
        conn = _ws_connect(browser_ws, max_size=32 * 1024 * 1024, open_timeout=10, ping_interval=None)
        try:
            conn.send(json.dumps({
                "id": 1, "method": "Target.createTarget",
                "params": {"url": url, "background": True},
            }))
            deadline = time.time() + 10
            while time.time() < deadline:
                d = json.loads(conn.recv(timeout=max(0.1, deadline - time.time())))
                if d.get("id") == 1:
                    if "error" in d:
                        raise RuntimeError(f"Target.createTarget error: {d['error']}")
                    target_id = d.get("result", {}).get("targetId")
                    break
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if not target_id:
            raise RuntimeError("background_tab: Target.createTarget returned no targetId")
        # Resolve the page-level WebSocket for the new target.
        for t in requests.get(f"http://127.0.0.1:{port}/json/list", timeout=10).json():
            if t.get("id") == target_id:
                drv = cls(t["webSocketDebuggerUrl"], target_id)
                drv._url_cache = t.get("url", url)
                drv._open()
                return drv
        raise RuntimeError("background_tab: created target not found in /json/list")

    def close_tab(self) -> None:
        """Close the underlying tab via CDP HTTP. Use after fresh_tab() posts."""
        self.close()
        try:
            requests.get(f"http://127.0.0.1:9222/json/close/{self._target_id}", timeout=5)
        except Exception:
            pass

    def wait_with_keepalive(self, total_s: float, ping_every_s: float = 8.0,
                            progress_log_label: str | None = None) -> None:
        """Sleep `total_s` while pinging CDP every `ping_every_s` to keep the
        WebSocket alive. Used during long uploads (TikTok video upload can run
        45-120s and Chrome's CDP WebSocket idles out around 30s without traffic).

        Each ping is a cheap Runtime.evaluate('1') - costs ~1ms but keeps the
        keepalive timer reset.
        """
        deadline = time.time() + total_s
        cycle = 0
        while time.time() < deadline:
            wait_for = min(ping_every_s, deadline - time.time())
            if wait_for <= 0:
                break
            time.sleep(wait_for)
            cycle += 1
            if time.time() >= deadline:
                break
            try:
                self._send("Runtime.evaluate",
                           {"expression": "1", "returnByValue": True},
                           timeout=5)
                if progress_log_label and cycle % 3 == 0:
                    log.info(f"  {progress_log_label}: keepalive ping {cycle} "
                             f"({int(time.time() - (deadline - total_s))}s elapsed)")
            except Exception as ex:
                log.debug(f"keepalive ping failed (will retry): {ex}")

    @classmethod
    def for_platform(cls, platform: str, port: int = 9222,
                     fallback_url: str | None = None,
                     auto_open: bool = True) -> "CdpDriver":
        """Find the open tab for this platform; open a new one if missing."""
        hints = _PLATFORM_HINTS.get(platform, ())
        tabs = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=10).json()
        for t in tabs:
            if t.get("type") != "page":
                continue
            url = t.get("url", "")
            if any(h in url for h in hints):
                log.info(f"cdp: reusing {platform} tab {url[:70]}")
                drv = cls(t["webSocketDebuggerUrl"], t.get("id", ""))
                drv._url_cache = url
                drv._open()
                return drv
        # Not found -> open a new tab via CDP HTTP /json/new
        if not auto_open or not fallback_url:
            raise RuntimeError(f"no open tab for {platform} and auto_open=False")
        log.info(f"cdp: opening new {platform} tab -> {fallback_url}")
        r = requests.put(f"http://127.0.0.1:{port}/json/new?{fallback_url}", timeout=10)
        t = r.json()
        drv = cls(t["webSocketDebuggerUrl"], t.get("id", ""))
        drv._url_cache = fallback_url
        drv._open()
        return drv

    # ─── ws lifecycle ──────────────────────────────────────────────────────────
    def _open(self) -> None:
        # Use synchronous websockets client (websockets.sync.client) - pure Python,
        # no asyncio loop juggling.
        from websockets.sync.client import connect
        # ping_interval=None — see fresh_tab(): the default 20s WS keepalive closes the
        # socket when a heavy upload page stalls the CDP thread. CDP needs no WS pings.
        self._ws = connect(self._ws_url, max_size=32 * 1024 * 1024, open_timeout=10, ping_interval=None)
        # Enable Page domain so we can subscribe to load events
        self._send("Page.enable")
        self._send("DOM.enable")
        self._send("Runtime.enable")
        # 2026-05-21 -- intercept native OS file-chooser dialogs so they
        # NEVER show on the operator's screen. Triggered by LinkedIn's
        # "Add media" + similar buttons across platforms when set_input_files
        # races against the browser's user-activation file-picker handler
        # (Chrome 130+). With this enabled, Chrome fires Page.fileChooserOpened
        # event instead of showing the OS dialog, and we satisfy it via
        # DOM.setFileInputFiles. Reference:
        # https://chromedevtools.github.io/devtools-protocol/tot/Page/#method-setInterceptFileChooserDialog
        try:
            self._send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5)
        except Exception:
            # Older Chrome versions may not support this method — fall back
            # to the prior race-condition behavior (rare picker flashes).
            pass

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            finally:
                self._ws = None

    def __enter__(self) -> "CdpDriver":
        return self

    def __exit__(self, *a) -> None:
        self.close()

    # ─── low-level CDP I/O ─────────────────────────────────────────────────────
    def _send(self, method: str, params: dict | None = None, timeout: float = 30.0) -> Any:
        if self._ws is None:
            raise RuntimeError("driver not opened")
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        self._ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._ws.recv_messages_lock = None  # type: ignore[attr-defined]
            raw = self._ws.recv(timeout=max(0.1, deadline - time.time()))
            d = json.loads(raw)
            if d.get("id") == self._id:
                if "error" in d:
                    raise RuntimeError(f"CDP {method} error: {d['error']}")
                return d.get("result", {})
            # else: it's an event we don't care about; drop and loop
        raise TimeoutError(f"CDP {method} timed out after {timeout}s")

    # ─── public Page-like surface ──────────────────────────────────────────────
    @property
    def url(self) -> str:
        return self._url_cache

    def bring_to_front(self) -> None:
        # 2026-06-02: NO-OP in background mode. Page.bringToFront raises the OS
        # Chrome window + steals the operator's focus mid-work (their complaint).
        # CDP input (Input.dispatchMouseEvent / insertText) injects directly into
        # the target tab's renderer over its WS session — it does NOT require the
        # window to be focused or the tab active. So raising the window is
        # unnecessary cruft. Skipped whenever the bot runs as the dedicated
        # background Chrome (CONTENTOPS_USE_DEDICATED_CHROME=1) or when
        # CONTENTOPS_BACKGROUND_POST=1 is set. Set CONTENTOPS_FOREGROUND_POST=1
        # to restore the old raise-window behavior for debugging.
        import os as _os
        if _os.environ.get("CONTENTOPS_FOREGROUND_POST", "0") == "1":
            self._send("Page.bringToFront")
            return
        if (_os.environ.get("CONTENTOPS_USE_DEDICATED_CHROME", "0") == "1"
                or _os.environ.get("CONTENTOPS_BACKGROUND_POST", "0") == "1"):
            return  # background: do not raise the window
        self._send("Page.bringToFront")

    def goto(self, url: str, timeout: float = 30.0, wait_until: str = "load") -> None:
        self._send("Page.navigate", {"url": url}, timeout=timeout)
        self._url_cache = url
        # Wait for load event by polling document.readyState
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready = self.evaluate("document.readyState")
            if ready in ("complete", "interactive"):
                # let scripts settle
                time.sleep(0.5)
                return
            time.sleep(0.2)
        log.warning(f"goto {url}: load did not complete within {timeout}s - proceeding anyway")

    def evaluate(self, expression: str, timeout: float = 15.0) -> Any:
        # Normalize three input styles:
        #   1. plain JS expression  -> "document.title"   (eval as-is)
        #   2. arrow function       -> "() => {...}"      (auto-invoke as IIFE)
        #   3. statement block      -> "let x=1; return x" (wrap + invoke)
        expr = expression.strip()
        if expr.startswith("() =>") or expr.startswith("()=>"):
            # Already-arrow-function - auto-invoke
            wrapped = f"({expr})()"
        elif expr.startswith("(") and expr.endswith(")"):
            # Already an invocation
            wrapped = expr
        elif "\n" in expr or "return " in expr:
            # Multi-line / has return -> wrap as IIFE
            wrapped = f"(() => {{ {expr} }})()"
        else:
            wrapped = expr
        r = self._send("Runtime.evaluate", {
            "expression": wrapped,
            "returnByValue": True,
            "awaitPromise": True,
        }, timeout=timeout)
        if r.get("exceptionDetails"):
            # 2026-05-26 — extract the FULL thrown error message, not just
            # CDP's wrapper text. Previously this returned "Uncaught" with
            # no specifics — operators had no idea why JS threw. The actual
            # message lives in exception.description (e.g. "Error: Composer
            # entry button not found. Samples: ...") and exception.value.
            ed = r["exceptionDetails"]
            wrapper = ed.get("text") or "Uncaught"
            exc = ed.get("exception") or {}
            details = exc.get("description") or exc.get("value") or ""
            full = f"{wrapper} — {details}".strip(" —") if details else wrapper
            raise RuntimeError(f"JS error: {full}")
        return r.get("result", {}).get("value")

    def wait_for_selector(self, selector: str, timeout: float = 10.0,
                          state: str = "visible") -> bool:
        # state: visible|attached|hidden|detached
        deadline = time.time() + timeout
        sel_json = json.dumps(selector)
        while time.time() < deadline:
            if state in ("visible", "attached"):
                found = self.evaluate(f"""
                    () => {{
                      const el = document.querySelector({sel_json});
                      if (!el) return false;
                      if ({json.dumps(state == "attached")}) return true;
                      const r = el.getBoundingClientRect();
                      return r.width > 0 && r.height > 0;
                    }}
                """)
            else:  # hidden / detached
                found = self.evaluate(f"""
                    () => {{
                      const el = document.querySelector({sel_json});
                      if ({json.dumps(state == "detached")}) return !el;
                      if (!el) return true;
                      const r = el.getBoundingClientRect();
                      return r.width === 0 || r.height === 0;
                    }}
                """)
            if found:
                return True
            time.sleep(0.2)
        raise TimeoutError(f"wait_for_selector {selector!r} state={state} timed out")

    def click(self, selector: str, timeout: float = 8.0) -> None:
        """Click via JS - prefers the element itself when it is directly
        actionable (contenteditable / input / textarea / button / link / role=button).
        Falls back to walking up to a clickable ancestor for things like
        an SVG icon inside a button.
        """
        self.wait_for_selector(selector, timeout=timeout)
        sel_json = json.dumps(selector)
        self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found: ' + {sel_json});
              // Already actionable? Click + focus directly.
              const isActionable = (
                ['BUTTON','A','INPUT','TEXTAREA'].includes(el.tagName) ||
                el.getAttribute('role') === 'button' ||
                el.getAttribute('role') === 'textbox' ||
                el.isContentEditable
              );
              if (isActionable) {{
                if (el.focus) el.focus();
                el.click();
                return;
              }}
              // Otherwise walk up to find a clickable ancestor (e.g. SVG inside button)
              let t = el;
              while (t && !['BUTTON','A','INPUT'].includes(t.tagName) &&
                     t.getAttribute('role') !== 'button') {{
                t = t.parentElement;
                if (!t || t === document.body) {{ t = el; break; }}
              }}
              if (t.focus) t.focus();
              t.click();
            }}
        """)

    def fill(self, selector: str, text: str) -> None:
        """Set the value of an <input>/<textarea> via JS + dispatch input event."""
        self.wait_for_selector(selector)
        sel_json = json.dumps(selector)
        text_json = json.dumps(text)
        self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found');
              el.focus();
              const desc = Object.getOwnPropertyDescriptor(el.__proto__, 'value');
              if (desc && desc.set) {{
                desc.set.call(el, {text_json});
              }} else {{
                el.value = {text_json};
              }}
              el.dispatchEvent(new Event('input', {{bubbles: true}}));
              el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }}
        """)

    def type(self, selector: str, text: str, delay: float = 0.02) -> None:
        """Focus selector then type each char via Input.insertText (cleanest path)."""
        self.wait_for_selector(selector)
        sel_json = json.dumps(selector)
        self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found');
              el.focus();
            }}
        """)
        self.keyboard.type(text, delay=delay)

    def type_into_lexical(self, selector: str, text: str) -> None:
        """Type into a Lexical / Slate / Draft contenteditable editor.

        Strategy: dispatch a synthetic ClipboardEvent('paste') with the text
        in DataTransfer. Lexical, Slate, Draft, ProseMirror all listen for
        paste events and process the plain-text data via their input handlers.
        This works where execCommand('insertText') silently no-ops on
        editors that intercept beforeinput.
        """
        self.wait_for_selector(selector)
        sel_json = json.dumps(selector)
        text_json = json.dumps(text)
        self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found: ' + {sel_json});
              // Ensure focus lands on the actual contenteditable surface
              let target = el;
              if (!target.isContentEditable) {{
                const inner = el.querySelector('[contenteditable="true"]');
                if (inner) target = inner;
              }}
              target.focus();
              // Move caret to end of any existing content
              const sel = window.getSelection();
              const range = document.createRange();
              range.selectNodeContents(target);
              range.collapse(false);
              sel.removeAllRanges();
              sel.addRange(range);
              // Dispatch a paste event - Lexical/Slate process this
              const dt = new DataTransfer();
              dt.setData('text/plain', {text_json});
              target.dispatchEvent(new ClipboardEvent('paste', {{
                bubbles: true, cancelable: true, clipboardData: dt
              }}));
              // Fallback: also try execCommand if paste did nothing
              if (target.innerText && target.innerText !== {text_json}) {{
                document.execCommand('insertText', false, {text_json});
              }}
            }}
        """)

    def fill_lexical(self, selector: str, text: str) -> None:
        """Clear AND fill a Lexical/Slate/Draft contenteditable editor.

        Used by TikTok, Instagram, Threads which all pre-populate the caption
        field with the filename. We must clear first, then paste the real
        caption.

        Strategy:
          1. Focus the contenteditable surface (drilling into inner [contenteditable])
          2. Select all existing content
          3. execCommand('delete') to remove it
          4. Fallback: target.innerText = '' (works on plain contenteditable)
          5. Dispatch synthetic ClipboardEvent('paste') with the new text
          6. Fallback: execCommand('insertText') if paste didn't take
        """
        self.wait_for_selector(selector)
        sel_json = json.dumps(selector)
        text_json = json.dumps(text)
        self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found: ' + {sel_json});
              let target = el;
              if (!target.isContentEditable) {{
                const inner = el.querySelector('[contenteditable="true"]');
                if (inner) target = inner;
              }}
              target.focus();
              // Step 1: select all existing content
              const sel = window.getSelection();
              const range = document.createRange();
              range.selectNodeContents(target);
              sel.removeAllRanges();
              sel.addRange(range);
              // Step 2: delete selected
              try {{ document.execCommand('delete', false); }} catch (e) {{}}
              // Step 3: brute-force fallback if still has content
              if (target.innerText && target.innerText.length > 0) {{
                target.innerText = '';
                target.dispatchEvent(new InputEvent('input', {{
                  bubbles: true, inputType: 'deleteContentBackward'
                }}));
              }}
              // Step 4: insert via synthetic paste (Lexical/Slate/Draft path)
              const dt = new DataTransfer();
              dt.setData('text/plain', {text_json});
              target.dispatchEvent(new ClipboardEvent('paste', {{
                bubbles: true, cancelable: true, clipboardData: dt
              }}));
              // Step 5: execCommand fallback
              if (!target.innerText || target.innerText.indexOf({text_json}.slice(0, 20)) === -1) {{
                document.execCommand('insertText', false, {text_json});
              }}
            }}
        """)

    def set_input_files(self, selector: str, file_path: str | Path) -> None:
        """Upload a file via DOM.setFileInputFiles on the file <input> backendNodeId."""
        self.wait_for_selector(selector, state="attached")
        sel_json = json.dumps(selector)
        # Get the node for the input
        doc = self._send("DOM.getDocument", {"depth": 0})
        root_node = doc["root"]["nodeId"]
        q = self._send("DOM.querySelector", {
            "nodeId": root_node, "selector": selector,
        })
        node_id = q.get("nodeId", 0)
        if not node_id:
            raise RuntimeError(f"file input not found: {selector}")
        path_str = str(Path(file_path).resolve())
        self._send("DOM.setFileInputFiles", {
            "files": [path_str], "nodeId": node_id,
        })

    def set_files_via_chooser(self, coords: dict, file_path, timeout: float = 25.0) -> bool:
        """Attach a file to an <input type=file> that is hidden / in a CLOSED shadow
        root, triggered by a button at `coords` ({x,y}) — e.g. LinkedIn's 'Video'
        button, whose input is unreachable by querySelector.

        CRITICAL: the trigger must be a TRUSTED click. A synthetic JS .click() does
        NOT satisfy the browser's user-activation gate for opening a file picker, so
        no chooser fires. We dispatch a real CDP mouse click (which DOES set user
        activation). setInterceptFileChooserDialog (enabled in _open) then fires
        Page.fileChooserOpened carrying the input's backendNodeId (suppressing the OS
        dialog); we scan the socket for it (the normal _send loop drops events) and
        DOM.setFileInputFiles on that node. Returns True if the file was set.
        """
        path_str = str(Path(file_path).resolve())
        x, y = coords["x"], coords["y"]
        # TRUSTED click (user-activation) to trigger the file chooser.
        self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        time.sleep(0.05)
        self._id += 1
        self._ws.send(json.dumps({"id": self._id, "method": "Input.dispatchMouseEvent",
                                   "params": {"type": "mousePressed", "x": x, "y": y,
                                              "button": "left", "clickCount": 1}}))
        self._id += 1
        self._ws.send(json.dumps({"id": self._id, "method": "Input.dispatchMouseEvent",
                                   "params": {"type": "mouseReleased", "x": x, "y": y,
                                              "button": "left", "clickCount": 1}}))
        deadline = time.time() + timeout
        backend_node = None
        while time.time() < deadline:
            try:
                raw = self._ws.recv(timeout=max(0.1, deadline - time.time()))
            except Exception:
                break
            d = json.loads(raw)
            if d.get("method") == "Page.fileChooserOpened":
                backend_node = d.get("params", {}).get("backendNodeId")
                if backend_node:
                    break
        if not backend_node:
            log.warning("set_files_via_chooser: no Page.fileChooserOpened after trusted click")
            return False
        try:
            self._send("DOM.setFileInputFiles",
                       {"files": [path_str], "backendNodeId": backend_node})
            log.info(f"set_files_via_chooser: set file on backendNodeId={backend_node}")
            return True
        except Exception as e:
            log.warning(f"set_files_via_chooser: setFileInputFiles failed: {e}")
            return False

    def click_real(self, selector: str, timeout: float = 8.0) -> None:
        """Click via Input.dispatchMouseEvent (real isTrusted=true mouse click).

        Use this for submit buttons on Lexical/Meta editors (Threads, IG)
        which silently reject synthetic .click() calls but accept real
        CDP mouse events. Computes element center then dispatches a real
        click pair (mouseMoved + mousePressed + mouseReleased).
        """
        self.wait_for_selector(selector, timeout=timeout)
        sel_json = json.dumps(selector)
        coords = self.evaluate(f"""
            () => {{
              const el = document.querySelector({sel_json});
              if (!el) throw new Error('not found');
              const r = el.getBoundingClientRect();
              return {{x: r.left + r.width/2, y: r.top + r.height/2}};
            }}
        """)
        if not coords:
            raise RuntimeError(f"could not locate {selector}")
        self._send("Input.dispatchMouseEvent",
                   {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
        time.sleep(0.08)
        self._send("Input.dispatchMouseEvent",
                   {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                    "button": "left", "clickCount": 1})
        time.sleep(0.05)
        self._send("Input.dispatchMouseEvent",
                   {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                    "button": "left", "clickCount": 1})

    def click_real_in_dialog(self, text_match: str, timeout: float = 8.0) -> None:
        """Real mouse click on a button whose innerText matches `text_match`
        inside the first visible modal-like wrapper. Used for "Post" / "Share"
        submit buttons that synthetic clicks can't trigger.

        2026-05-21: searches [role="dialog"] first (LinkedIn / IG modals), then
        falls through to [role="presentation"] with an aria-modal or
        inner-textbox heuristic (Threads moved its compose modal there).
        """
        deadline = time.time() + timeout
        coords = None
        while time.time() < deadline:
            coords = self.evaluate(f"""
                () => {{
                  // Search every modal-like wrapper (dialog OR presentation)
                  // for a button whose innerText is EXACTLY text_match. 2026-05-21:
                  // Threads uses [role="presentation"] without aria-modal, and the
                  // editor may not be a sibling of the Post button (video preview
                  // replaces the contenteditable mid-upload), so we can't gate by
                  // "modal contains editor". Just find the button itself anywhere
                  // inside any presentation/dialog wrapper.
                  const wrappers = [
                    ...document.querySelectorAll('[role="dialog"], [role="presentation"]')
                  ];
                  for (const w of wrappers) {{
                    const btn = [...w.querySelectorAll('div[role="button"], button')]
                      .filter(el => el.getBoundingClientRect().width > 5)
                      .filter(el => (el.innerText || '').trim() === {json.dumps(text_match)})[0];
                    if (btn) {{
                      const r = btn.getBoundingClientRect();
                      return {{x: r.left + r.width/2, y: r.top + r.height/2}};
                    }}
                  }}
                  return null;
                }}
            """)
            if coords:
                break
            time.sleep(0.3)
        if not coords:
            raise TimeoutError(f"no '{text_match}' button in dialog within {timeout}s")
        self._send("Input.dispatchMouseEvent",
                   {"type": "mouseMoved", "x": coords["x"], "y": coords["y"]})
        time.sleep(0.08)
        self._send("Input.dispatchMouseEvent",
                   {"type": "mousePressed", "x": coords["x"], "y": coords["y"],
                    "button": "left", "clickCount": 1})
        time.sleep(0.05)
        self._send("Input.dispatchMouseEvent",
                   {"type": "mouseReleased", "x": coords["x"], "y": coords["y"],
                    "button": "left", "clickCount": 1})

    # ─── AGENTIC layer: act by MEANING, not brittle CSS selectors ──────────────
    # 2026-05-29 — research-validated foundation (Stagehand-v3 pattern + autobrowse
    # strategy.md loop). The accessibility tree is the cheap (~4k tokens), reliable
    # agentic signal (beats vision by 12-17 pts on reliability). Find "the Post
    # button" by its accessible name+role so the flow SELF-HEALS when a platform
    # changes its DOM — instead of the ~90 hardcoded-selector bugs we kept fixing.
    # An LLM (local Qwen3-8B on the a11y text) is needed only when a pure-Python
    # name match is ambiguous — keeping token cost near zero.

    _INTERACTIVE_ROLES = frozenset({
        "button", "link", "textbox", "combobox", "checkbox", "radio", "menuitem",
        "tab", "switch", "searchbox", "slider", "option", "menuitemcheckbox",
        "menuitemradio", "listbox",
    })

    def ax_snapshot(self, interactive_only: bool = True) -> list[dict]:
        """Flattened accessibility-tree snapshot: [{role, name, value, backend_node_id}].

        This is the text the agentic planner reads to locate an element by MEANING.
        """
        try:
            self._send("Accessibility.enable", timeout=5)
        except Exception:
            pass  # some Chrome builds auto-enable on getFullAXTree
        res = self._send("Accessibility.getFullAXTree", {}, timeout=20)
        out: list[dict] = []
        for n in res.get("nodes", []):
            role = (n.get("role") or {}).get("value", "")
            name = (n.get("name") or {}).get("value", "")
            if interactive_only and (role not in self._INTERACTIVE_ROLES or not name):
                continue
            out.append({
                "role": role,
                "name": name,
                "value": (n.get("value") or {}).get("value", ""),
                "backend_node_id": n.get("backendDOMNodeId"),
            })
        return out

    def find_by_intent(self, name_contains: str, role: str | None = None,
                       exact: bool = False) -> dict | None:
        """Find an interactive element by accessible name (+ optional role).
        Pure-Python match — NO LLM for the common case. Prefers the shortest /
        exact name match. Returns the ax entry or None."""
        want = name_contains.strip().lower()
        best: dict | None = None
        for e in self.ax_snapshot(interactive_only=True):
            if role and e["role"] != role:
                continue
            nm = (e["name"] or "").strip().lower()
            if (nm == want) if exact else (want in nm):
                if best is None or len(nm) < len((best.get("name") or "")):
                    best = e
        return best

    def click_by_intent(self, name_contains: str, role: str = "button",
                        timeout: float = 8.0, exact: bool = False) -> bool:
        """Click an element found by accessible NAME+ROLE — self-healing, survives
        CSS/DOM changes. Resolves AX node -> DOM box -> real (isTrusted) mouse
        click (works on Lexical/Meta editors that reject synthetic clicks).

        The agentic replacement for brittle `click('svg[aria-label="..."]')`.
        Returns True if clicked.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            el = self.find_by_intent(name_contains, role=role, exact=exact)
            bnid = el.get("backend_node_id") if el else None
            if bnid:
                try:
                    box = self._send("DOM.getBoxModel", {"backendNodeId": bnid}, timeout=5)
                    q = box["model"]["content"]  # 4 corner pairs
                    cx = (q[0] + q[2] + q[4] + q[6]) / 4.0
                    cy = (q[1] + q[3] + q[5] + q[7]) / 4.0
                    self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
                    time.sleep(0.06)
                    self._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy,
                                                            "button": "left", "clickCount": 1})
                    time.sleep(0.05)
                    self._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy,
                                                            "button": "left", "clickCount": 1})
                    log.info(f"click_by_intent OK: {role} ~ '{name_contains}' -> '{(el or {}).get('name','')[:40]}'")
                    return True
                except Exception as ex:
                    log.warning(f"click_by_intent box/click failed: {type(ex).__name__}: {ex}")
            time.sleep(0.3)
        log.warning(f"click_by_intent: no {role} ~ '{name_contains}' in a11y tree within {timeout}s")
        return False

    def screenshot(self, path: str | Path) -> None:
        r = self._send("Page.captureScreenshot", {"format": "png"})
        import base64
        Path(path).write_bytes(base64.b64decode(r["data"]))


# ─── convenience helper: same shape as our existing page_for_platform() ────────
@contextmanager
def cdp_page_for(platform: str, fallback_url: str | None = None):
    """Context manager - yield a CdpDriver bound to the platform's tab."""
    drv = CdpDriver.for_platform(platform, fallback_url=fallback_url)
    try:
        yield drv
    finally:
        drv.close()
