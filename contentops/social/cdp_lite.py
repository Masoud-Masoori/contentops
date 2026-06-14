"""Minimal raw-CDP client (bypass Playwright when its connect_over_cdp hangs).

Playwright's connect_over_cdp on the operator's Chrome stalls at the
session-setup phase (verified 2026-05-15: raw Target.getTargets responds in
<1s, Playwright connect_over_cdp times out 90s). This module talks to Chrome's
debug port directly via JSON over WebSocket — no Playwright, no Node, no
target enumeration soup.

Public:
    new_tab(url) -> tab_dict                     # POST /json/new -> tab metadata
    close_tab(tab_id)                            # POST /json/close
    eval_in_tab(tab_id, js_expr, timeout=15)     # Runtime.evaluate
    wait_for(tab_id, js_predicate, timeout=20)   # poll Runtime.evaluate until truthy
    navigate(tab_id, url)                        # Page.navigate (waits for load)
    sleep_human(min_s, jitter_s)                 # consistent pacing

Use this for LinkedIn search / scrape ops while Playwright is wedged. For
clicking and typing flows (connect, DM), Playwright's existing humanized
helpers in session.py are richer — but we'll need to swap to this module
if those flows also hit the connect hang.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import urllib.request
import urllib.parse
from typing import Any

try:
    import websockets
except ImportError as e:
    raise ImportError("pip install websockets") from e

log = logging.getLogger("contentops.social.cdp_lite")

CDP_HTTP = "http://127.0.0.1:9222"
DEFAULT_NAV_TIMEOUT = 30


def _post(path: str) -> Any:
    req = urllib.request.Request(f"{CDP_HTTP}{path}", method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _get(path: str) -> Any:
    with urllib.request.urlopen(f"{CDP_HTTP}{path}", timeout=8) as r:
        return json.loads(r.read())


def new_tab(url: str) -> dict:
    """Create a new tab pointed at URL. Returns the tab dict (includes 'id' and 'webSocketDebuggerUrl')."""
    encoded = urllib.parse.quote(url, safe="")
    # /json/new is PUT in newer Chrome; GET still works on most
    req = urllib.request.Request(f"{CDP_HTTP}/json/new?{encoded}", method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            tab = json.loads(r.read())
    except Exception:
        # Fall back to GET (older Chrome)
        with urllib.request.urlopen(f"{CDP_HTTP}/json/new?{encoded}", timeout=10) as r:
            tab = json.loads(r.read())
    log.info(f"new tab: {tab.get('id')[:12]}... -> {url}")
    return tab


def close_tab(tab_id: str) -> None:
    try:
        with urllib.request.urlopen(f"{CDP_HTTP}/json/close/{tab_id}", timeout=8) as r:
            r.read()
    except Exception as e:
        log.warning(f"close_tab {tab_id[:12]} failed: {e}")


def list_tabs() -> list[dict]:
    return _get("/json")


def find_tab_with_url(url_contains: str) -> dict | None:
    """Return the first tab whose URL contains the given substring."""
    for t in list_tabs():
        if t.get("type") == "page" and url_contains in (t.get("url") or ""):
            return t
    return None


# --- WS / CDP RPC -------------------------------------------------------------

async def _send(ws, msg_id: int, method: str, params: dict | None = None) -> dict:
    body = {"id": msg_id, "method": method}
    if params:
        body["params"] = params
    await ws.send(json.dumps(body))
    # Drain until we get the response with matching id
    while True:
        raw = await ws.recv()
        data = json.loads(raw)
        if data.get("id") == msg_id:
            return data


async def _eval_async(tab_ws_url: str, expr: str, await_promise: bool, timeout: float) -> Any:
    async with websockets.connect(tab_ws_url, max_size=50_000_000) as ws:
        result = await asyncio.wait_for(
            _send(ws, 1, "Runtime.evaluate", {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": False,
            }),
            timeout=timeout,
        )
        if "error" in result:
            raise RuntimeError(f"CDP error: {result['error']}")
        res = result.get("result", {}).get("result", {})
        if res.get("subtype") == "error":
            raise RuntimeError(f"JS error: {res.get('description')}")
        return res.get("value")


def eval_in_tab(tab_id: str, js_expr: str, *, await_promise: bool = False, timeout: float = 15) -> Any:
    """Run JS in a tab and return the result. JS must return a JSON-serializable value."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        raise RuntimeError(f"tab {tab_id[:12]} not found")
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError(f"tab {tab_id[:12]} has no webSocketDebuggerUrl")
    return asyncio.run(_eval_async(ws_url, js_expr, await_promise, timeout))


async def _wait_async(tab_ws_url: str, predicate: str, timeout: float, poll_interval: float) -> bool:
    deadline = time.monotonic() + timeout
    async with websockets.connect(tab_ws_url, max_size=50_000_000) as ws:
        i = 0
        while time.monotonic() < deadline:
            i += 1
            try:
                result = await asyncio.wait_for(
                    _send(ws, i, "Runtime.evaluate", {
                        "expression": f"(()=>{{ try {{ return ({predicate}) ? true : false; }} catch(e) {{ return false; }} }})()",
                        "returnByValue": True,
                    }),
                    timeout=poll_interval + 2,
                )
                if result.get("result", {}).get("result", {}).get("value"):
                    return True
            except Exception:
                pass
            await asyncio.sleep(poll_interval)
    return False


def wait_for(tab_id: str, js_predicate: str, *, timeout: float = 20, poll_interval: float = 0.6) -> bool:
    """Poll the predicate (a JS boolean expression) until truthy or timeout."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        return False
    ws_url = tab.get("webSocketDebuggerUrl")
    return asyncio.run(_wait_async(ws_url, js_predicate, timeout, poll_interval))


def navigate(tab_id: str, url: str, *, timeout: float = DEFAULT_NAV_TIMEOUT) -> None:
    """Navigate the tab and wait for document.readyState == 'complete'."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        raise RuntimeError(f"tab {tab_id[:12]} not found")
    ws_url = tab.get("webSocketDebuggerUrl")

    async def _go():
        async with websockets.connect(ws_url, max_size=50_000_000) as ws:
            await asyncio.wait_for(
                _send(ws, 1, "Page.navigate", {"url": url}),
                timeout=timeout,
            )
    asyncio.run(_go())
    # Then poll readyState
    wait_for(tab_id, "document.readyState === 'complete'", timeout=timeout)


def sleep_human(min_s: float = 2.0, jitter_s: float = 3.0) -> None:
    time.sleep(min_s + random.random() * jitter_s)


# --- TRUSTED mouse events via Input.dispatchMouseEvent -----------------------
# Why: el.click() in JS fires events with isTrusted=false. LinkedIn (and most
# anti-bot systems) check this flag and silently no-op the click. CDP's
# Input.dispatchMouseEvent generates events that Chrome marks as isTrusted=true,
# indistinguishable from a real mouse click.

async def _dispatch_mouse_seq(ws_url: str, x: float, y: float, button: str = "left") -> None:
    async with websockets.connect(ws_url, max_size=50_000_000) as ws:
        await _send(ws, 1, "Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x, "y": y, "button": "none",
        })
        await asyncio.sleep(0.04 + random.random() * 0.08)
        await _send(ws, 2, "Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": button, "clickCount": 1,
        })
        await asyncio.sleep(0.04 + random.random() * 0.08)
        await _send(ws, 3, "Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": button, "clickCount": 1,
        })


def click_trusted_at(tab_id: str, x: float, y: float) -> bool:
    """Dispatch a trusted (isTrusted=true) left-click at (x, y) in the tab."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        return False
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        return False
    try:
        asyncio.run(_dispatch_mouse_seq(ws_url, x, y))
        return True
    except Exception as e:
        log.warning(f"click_trusted_at failed: {e}")
        return False


def click_trusted_by_js(tab_id: str, finder_js: str) -> str:
    """Find an element via JS (must return the element or null), scroll+coord it,
    then dispatch a trusted CDP mouse-click at its center.

    finder_js MUST be a JS expression that evaluates to the element (or null).
    Example: "(() => document.querySelector('button.foo'))()"

    Returns one of:
      "no_element"       — finder returned null
      "off_screen"       — element has zero size
      "click_dispatched" — trusted click fired
      "exception:<msg>"  — error
    """
    coord_js = f"""
    (() => {{
      const el = ({finder_js});
      if (!el) return null;
      try {{ el.scrollIntoView({{block: 'center', behavior: 'instant'}}); }} catch(e) {{}}
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return 'off_screen';
      return {{x: r.x + r.width/2, y: r.y + r.height/2}};
    }})()
    """
    try:
        result = eval_in_tab(tab_id, coord_js, timeout=5)
    except Exception as e:
        return f"exception:{e}"
    if result is None:
        return "no_element"
    if result == "off_screen":
        return "off_screen"
    if not click_trusted_at(tab_id, result["x"], result["y"]):
        return "dispatch_failed"
    return "click_dispatched"


def type_trusted(tab_id: str, text: str, *, per_char_delay_min_ms: int = 30, per_char_delay_max_ms: int = 80) -> bool:
    """Type text via CDP Input.insertText — generates trusted input events.

    Assumes a contenteditable/textarea is already focused (call click_trusted_by_js
    on the target field first).
    """
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        return False
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        return False

    async def _go():
        async with websockets.connect(ws_url, max_size=50_000_000) as ws:
            for i, ch in enumerate(text):
                await _send(ws, 100 + i, "Input.insertText", {"text": ch})
                await asyncio.sleep((per_char_delay_min_ms + random.random() * (per_char_delay_max_ms - per_char_delay_min_ms)) / 1000)
    try:
        asyncio.run(_go())
        return True
    except Exception as e:
        log.warning(f"type_trusted failed: {e}")
        return False


# --- HUMAN-PACED variants -----------------------------------------------------
# Added 2026-05-22 after LinkedIn restricted the account for too-fast / too-uniform
# behavior. These replace the bare trusted-click + trusted-type for sensitive
# flows like connect-with-note. The behavioral signature is the bottleneck —
# not the trustedness of the events themselves.

import math as _math  # noqa: E402

# Track virtual mouse position per tab so curves start from the last known location
_mouse_pos: dict[str, tuple[float, float]] = {}


def _bezier_path(x0: float, y0: float, x1: float, y1: float, steps: int = 22) -> list[tuple[float, float]]:
    """Quadratic Bezier from (x0,y0) to (x1,y1) with perpendicular bulge.
    Real human mouse movements curve because the wrist rotates — straight-line
    A→B is the #1 tell of synthetic input."""
    dx, dy = x1 - x0, y1 - y0
    dist = max(1.0, _math.hypot(dx, dy))
    nx, ny = -dy / dist, dx / dist
    bulge = dist * random.uniform(0.06, 0.22) * random.choice([-1, 1])
    cx = (x0 + x1) / 2 + nx * bulge
    cy = (y0 + y1) / 2 + ny * bulge
    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        t = k / steps
        # Ease-in-out: humans accelerate then decelerate
        t_eased = 3 * t * t - 2 * t * t * t
        bx = (1 - t_eased) ** 2 * x0 + 2 * (1 - t_eased) * t_eased * cx + t_eased ** 2 * x1
        by = (1 - t_eased) ** 2 * y0 + 2 * (1 - t_eased) * t_eased * cy + t_eased ** 2 * y1
        # Micro-jitter (hand tremor)
        pts.append((bx + random.uniform(-1.5, 1.5), by + random.uniform(-1.5, 1.5)))
    return pts


async def _curve_move_async(ws_url: str, pts: list[tuple[float, float]], duration_s: float) -> None:
    step_delay = duration_s / max(1, len(pts))
    async with websockets.connect(ws_url, max_size=50_000_000) as ws:
        for i, (x, y) in enumerate(pts):
            await ws.send(json.dumps({
                "id": i + 1,
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mouseMoved", "x": x, "y": y, "button": "none"},
            }))
            try:
                await asyncio.wait_for(ws.recv(), timeout=0.05)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(step_delay * random.uniform(0.85, 1.18))


def human_curve_move(tab_id: str, x: float, y: float, *, duration_s: float | None = None) -> bool:
    """Move the virtual cursor from last known position to (x, y) along a bezier curve."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab or not tab.get("webSocketDebuggerUrl"):
        return False
    ws_url = tab["webSocketDebuggerUrl"]
    fx, fy = _mouse_pos.get(tab_id, (random.uniform(200, 700), random.uniform(150, 500)))
    if duration_s is None:
        duration_s = random.uniform(0.4, 0.85)
    steps = random.randint(18, 28)
    pts = _bezier_path(fx, fy, x, y, steps=steps)
    try:
        asyncio.run(_curve_move_async(ws_url, pts, duration_s))
        _mouse_pos[tab_id] = (x, y)
        return True
    except Exception as e:
        log.warning(f"human_curve_move failed: {e}")
        return False


async def _click_at_async(ws_url: str, x: float, y: float) -> None:
    async with websockets.connect(ws_url, max_size=50_000_000) as ws:
        # Pre-press hover (eye-to-hand registration)
        await asyncio.sleep(random.uniform(0.10, 0.28))
        await _send(ws, 1, "Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
        })
        # Real-finger hold time
        await asyncio.sleep(random.uniform(0.05, 0.13))
        await _send(ws, 2, "Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
        })


def click_humanlike(tab_id: str, finder_js: str) -> str:
    """Find element, curve-move + hover + press/release. Status strings same as
    click_trusted_by_js: no_element | off_screen | click_dispatched | exception:<msg>"""
    coord_js = f"""
    (() => {{
      const el = ({finder_js});
      if (!el) return null;
      try {{ el.scrollIntoView({{block: 'center', behavior: 'smooth'}}); }} catch(e) {{}}
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return 'off_screen';
      // Humans aim somewhere INSIDE the button, not perfect center
      const tx = r.x + r.width  * (0.3 + Math.random() * 0.4);
      const ty = r.y + r.height * (0.3 + Math.random() * 0.4);
      return {{x: tx, y: ty}};
    }})()
    """
    try:
        coords = eval_in_tab(tab_id, coord_js, timeout=5)
    except Exception as e:
        return f"exception:{e}"
    if coords is None:
        return "no_element"
    if coords == "off_screen":
        return "off_screen"
    # Let smooth-scroll settle
    time.sleep(random.uniform(0.4, 0.85))
    if not human_curve_move(tab_id, coords["x"], coords["y"]):
        return "dispatch_failed"
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab:
        return "dispatch_failed"
    try:
        asyncio.run(_click_at_async(tab["webSocketDebuggerUrl"], coords["x"], coords["y"]))
        return "click_dispatched"
    except Exception as e:
        return f"exception:{e}"


async def _type_humanlike_async(ws_url: str, text: str) -> None:
    async with websockets.connect(ws_url, max_size=50_000_000) as ws:
        # Pre-typing thinking pause (humans don't type instantly when a field opens)
        await asyncio.sleep(random.uniform(0.8, 1.8))
        msg_id = 1000
        for ch in text:
            msg_id += 1
            await ws.send(json.dumps({"id": msg_id, "method": "Input.insertText", "params": {"text": ch}}))
            try:
                await asyncio.wait_for(ws.recv(), timeout=0.3)
            except asyncio.TimeoutError:
                pass
            # Base 80-200ms per char = 60-150 WPM (normal human typing)
            delay = random.uniform(0.08, 0.20)
            # 8% chance of mid-sentence thinking pause
            if random.random() < 0.08:
                delay += random.uniform(0.5, 2.0)
            # Longer pause after sentence-ending punctuation
            if ch in '.!?':
                delay += random.uniform(0.3, 0.8)
            elif ch == ',':
                delay += random.uniform(0.15, 0.4)
            elif random.random() < 0.15:
                delay *= 0.5  # occasional burst when confident
            await asyncio.sleep(delay)


def type_humanlike(tab_id: str, text: str) -> bool:
    """Type with realistic variability + thinking pauses. Use after focusing target."""
    tab = next((t for t in list_tabs() if t.get("id") == tab_id), None)
    if not tab or not tab.get("webSocketDebuggerUrl"):
        return False
    try:
        asyncio.run(_type_humanlike_async(tab["webSocketDebuggerUrl"], text))
        return True
    except Exception as e:
        log.warning(f"type_humanlike failed: {e}")
        return False


def human_dwell(tab_id: str, *, min_s: float = 15, max_s: float = 45) -> None:
    """Dwell on the page like a human would: read header, scroll, scroll back.

    Real users when landing on a profile:
      1. Read header (3-6s)
      2. Scroll down in 2-4 bursts (5-15s)
      3. Sometimes scroll back up
      4. Total: 15-45s before any action
    """
    total = random.uniform(min_s, max_s)
    log.info(f"human_dwell: budget {total:.1f}s")
    start = time.time()
    time.sleep(random.uniform(3, 6))  # initial read
    n_scrolls = random.randint(2, 4)
    for _ in range(n_scrolls):
        if time.time() - start > total * 0.7:
            break
        dy = random.randint(300, 900)
        try:
            eval_in_tab(tab_id, f"window.scrollBy({{top: {dy}, behavior: 'smooth'}})", timeout=3)
        except Exception:
            pass
        time.sleep(random.uniform(2.5, 5.5))
    # 30% chance to scroll partway back up before returning to top
    if random.random() < 0.30:
        try:
            eval_in_tab(tab_id, f"window.scrollBy({{top: -{random.randint(400, 1200)}, behavior: 'smooth'}})", timeout=3)
        except Exception:
            pass
        time.sleep(random.uniform(1.5, 3.5))
    # Scroll back to top so the action bar is in view
    try:
        eval_in_tab(tab_id, "window.scrollTo({top: 0, behavior: 'smooth'})", timeout=3)
    except Exception:
        pass
    time.sleep(random.uniform(1.5, 3.0))
    log.info(f"human_dwell: spent {time.time()-start:.1f}s")
