"""Human-like behavior utilities for CDP-driven social posters.

Why this module exists: 2026-05-22 LinkedIn restricted our account after
the overnight burst. Bot detection on every major platform looks at:
  - Posting cadence variance (we were metronomic — every 12 min on the dot)
  - Click timing fingerprint (synthetic CDP clicks dispatch in ~10ms,
    humans take 80-300ms between mousedown and mouseup)
  - Mouse movement path (synthetic goes A→B in one event, humans curve)
  - Keystroke timing (uniform = bot, variable = human; with rare pauses
    and occasional backspace = clearly human)
  - Idle "reading" pauses between actions (humans look at the screen)

This module provides drop-in primitives that make our CDP automation
look human enough to avoid those signatures, without changing the
posting logic itself.

Use:
    from contentops.social.human_pacing import (
        human_sleep, human_type, human_click, jitter_ms,
    )

    human_sleep(2.0, 4.5)              # sleep 2.0-4.5s, weighted natural
    human_type(drv, "hello world")     # type with per-char jitter + occasional pause
    human_click(drv, x, y)             # multi-step move + brief hover + click
    jitter_ms(120)                      # return 90-160ms (±25% jitter around 120)
"""
from __future__ import annotations

import math
import random
import time
from typing import Any


def jitter_ms(base_ms: int, *, low: float = 0.75, high: float = 1.35) -> int:
    """Return base_ms scaled by a random factor in [low, high].

    Default range produces 75% to 135% of base — captures normal human
    variance without going extreme. For more variable cases (long thinking
    pauses) widen the range manually.
    """
    return int(base_ms * random.uniform(low, high))


def human_sleep(min_s: float, max_s: float | None = None) -> None:
    """Sleep a random duration in [min_s, max_s] (uniform).

    If max_s is None, treat min_s as a "target" with ±20% jitter.
    Always uses time.sleep — non-blocking variants live in async-pacing.
    """
    if max_s is None:
        # Single-arg: treat as target with ±20% jitter
        actual = min_s * random.uniform(0.80, 1.20)
    else:
        actual = random.uniform(min_s, max_s)
    time.sleep(max(0.05, actual))


def human_reading_pause(words: int) -> None:
    """Pause as if reading `words` words. Humans read ~250 WPM = ~4.2 wps.

    Used between major UI states (e.g. after a modal opens, before clicking
    OK — humans actually read the message). Caps at 4s for short content.
    """
    if words <= 0:
        return
    # 4.2 wps ± 30% for individual variance
    duration = (words / 4.2) * random.uniform(0.7, 1.3)
    time.sleep(min(4.0, max(0.4, duration)))


def human_type(drv: Any, text: str, *,
               base_delay_ms: int = 90,
               long_pause_chance: float = 0.04,
               typo_chance: float = 0.0) -> None:
    """Type into the focused element with human-like timing.

    Uses drv.keyboard.type_chars for the actual character dispatch (real
    keydown/keyup events, not Input.insertText) so the page sees genuine
    keyboard input. Adds per-character timing jitter + occasional long
    "thinking" pauses + optional rare typo-then-backspace.

    Args:
        drv: CdpDriver instance
        text: text to type
        base_delay_ms: average ms between keystrokes (default 90 → ~7 chars/sec)
        long_pause_chance: probability per char of a 400-900ms "thinking" pause
        typo_chance: probability per char of typing a wrong char then backspacing
                     (NOT recommended — leaves edit trail in some editor undo stacks)
    """
    for i, ch in enumerate(text):
        # Optional typo-then-fix simulation (off by default)
        if typo_chance and random.random() < typo_chance and ch.isalpha():
            wrong = chr(ord(ch) + random.choice([-1, 1]))
            if wrong.isalpha():
                drv.keyboard.type_chars(wrong, delay=jitter_ms(base_delay_ms) / 1000)
                time.sleep(jitter_ms(180) / 1000)  # notice typo
                drv.keyboard.press("Backspace")
                time.sleep(jitter_ms(100) / 1000)
        # Type the character
        drv.keyboard.type_chars(ch, delay=jitter_ms(base_delay_ms) / 1000)
        # Occasional long pause (mid-sentence "thinking")
        if random.random() < long_pause_chance and i > 5:
            time.sleep(jitter_ms(600, low=0.7, high=1.5) / 1000)


def _bezier_points(x0: float, y0: float, x1: float, y1: float,
                   steps: int = 14) -> list[tuple[float, float]]:
    """Quadratic Bezier path from (x0,y0) to (x1,y1) with a perpendicular bulge.

    Humans don't move the mouse in straight lines — even short moves curve
    slightly because the wrist/forearm rotates. A quadratic Bezier with the
    control point offset perpendicular from the midpoint by a random amount
    produces a natural-looking arc.
    """
    # Midpoint perpendicular offset (bulge magnitude scales with distance)
    dx, dy = x1 - x0, y1 - y0
    dist = max(1.0, math.hypot(dx, dy))
    # Perpendicular unit vector
    nx, ny = -dy / dist, dx / dist
    # Bulge magnitude: 6-22% of distance, random side
    bulge = dist * random.uniform(0.06, 0.22) * random.choice([-1, 1])
    cx, cy = (x0 + x1) / 2 + nx * bulge, (y0 + y1) / 2 + ny * bulge
    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        t = k / steps
        # Quadratic Bezier formula
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t ** 2 * x1
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t ** 2 * y1
        pts.append((bx, by))
    return pts


def human_mouse_move(drv: Any, target_x: float, target_y: float,
                     *, from_x: float = 0, from_y: float = 0,
                     steps: int = 14) -> None:
    """Move the mouse from (from_x,from_y) to (target_x,target_y) along
    a curved path with per-step jittered timing.

    Each Input.dispatchMouseEvent fires a mouseMoved event the page can
    register via mousemove listener. Cumulatively, this looks like real
    cursor movement to anti-bot systems that monitor mousemove fingerprints.
    """
    pts = _bezier_points(from_x, from_y, target_x, target_y, steps=steps)
    for x, y in pts:
        drv._send("Input.dispatchMouseEvent",
                  {"type": "mouseMoved", "x": x, "y": y})
        # Small inter-step delay — humans move at ~600-1200 px/sec which
        # translates to roughly 8-20ms per step for short moves
        time.sleep(jitter_ms(12) / 1000)


def human_click(drv: Any, x: float, y: float,
                *, from_x: float | None = None, from_y: float | None = None,
                hover_ms: int = 180) -> None:
    """Click at (x,y) with full human-like envelope:

      1. Curved mouse move FROM previous position TO target
      2. Brief hover (eye-to-hand registration delay, 100-280ms)
      3. mousePressed
      4. SHORT random hold (40-120ms, like a real finger click)
      5. mouseReleased

    If from_x/from_y not provided, default to a random point ~150-400px
    away from the target — simulates "the cursor was somewhere else
    before this click".
    """
    if from_x is None or from_y is None:
        # Random starting point in a ring 150-400px away from target
        angle = random.uniform(0, 2 * math.pi)
        radius = random.uniform(150, 400)
        from_x = x + math.cos(angle) * radius
        from_y = y + math.sin(angle) * radius
    human_mouse_move(drv, x, y, from_x=from_x, from_y=from_y)
    time.sleep(jitter_ms(hover_ms) / 1000)
    drv._send("Input.dispatchMouseEvent",
              {"type": "mousePressed", "x": x, "y": y,
               "button": "left", "clickCount": 1})
    # Real-finger click hold time: 40-120ms
    time.sleep(jitter_ms(70, low=0.6, high=1.7) / 1000)
    drv._send("Input.dispatchMouseEvent",
              {"type": "mouseReleased", "x": x, "y": y,
               "button": "left", "clickCount": 1})


def human_scroll(drv: Any, dy: int, *, steps: int = 5) -> None:
    """Scroll by `dy` pixels in multiple smaller wheel events.

    Native Input.dispatchMouseEvent with type='mouseWheel' lets us fire
    incremental wheel deltas. Real human scrolls aren't single 800-px
    teleports — they're 5-10 smaller wheel ticks with varying speed.
    """
    per_step = dy / max(1, steps)
    for _ in range(steps):
        drv._send("Input.dispatchMouseEvent",
                  {"type": "mouseWheel", "x": 540, "y": 400,
                   "deltaX": 0, "deltaY": per_step})
        time.sleep(jitter_ms(80) / 1000)
