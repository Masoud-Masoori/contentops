"""ContentOps tray app — the Slack-style background launcher.

WHAT THIS IS
============
One Python process that:
  1. Shows a system tray icon (next to the Windows clock).
  2. Boots the dashboard (uvicorn :4008) as a child subprocess (silent — the
     contentops package's silent_io patch ensures CREATE_NO_WINDOW).
  3. Right-click the icon → menu: Open Dashboard | RUN | PAUSE | STOP | Quit.
  4. Icon color tracks ContentOps state: 🟢 running, 🟡 paused, 🔴 stopped.
  5. Quit stops the dashboard subprocess cleanly + exits.

LAUNCH
======
Always via pythonw.exe (no console). Recommended ways:

  1. Manual one-shot:
       .\\.venv\\Scripts\\pythonw.exe -m contentops.tray_app

  2. Auto-start on Windows login:
       run `python -m contentops.tray_app --install-autostart` ONCE.
       This drops a shortcut into shell:startup that runs the tray app via
       pythonw.exe at every login. No CMD window; same as how Slack starts.

  3. Auto-start now AND on every login:
       run `python -m contentops.tray_app --install-autostart --start-now`

WHY
===
Operator quote 2026-05-28: "if you open this app everything is going and do
in background no pop up in middle of the way." This is the canonical Windows
tray-app pattern that Slack, Spotify, Discord, OneDrive all use. ONE icon,
runs silent, browser tab is the visible UI, Quit stops everything.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

# Importing contentops triggers the global subprocess silencer
import contentops  # noqa: F401
from contentops.app_state import (
    pause_for_minutes, pause_indefinitely, read_state, start, stop,
)

# pystray + Pillow loaded lazily so --install-autostart works without them
# (shortcut creation doesn't need a GUI library).
ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_PORT = 4008
DASHBOARD_URL = f"http://127.0.0.1:{DASHBOARD_PORT}/"
LOG_FILE = ROOT / "data" / "tray.log"


# ── Log helper ──────────────────────────────────────────────────────────────
def log(level: str, msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level}] {msg}\n")
    except Exception:
        pass


# ── Dashboard subprocess management ─────────────────────────────────────────
class DashboardProcess:
    """Boots the uvicorn dashboard as a child + keeps a handle for shutdown."""

    def __init__(self):
        self.proc: Optional[subprocess.Popen] = None

    def start(self) -> None:
        if self.is_running():
            return
        pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
        if not pyw.exists():
            pyw = ROOT / ".venv" / "Scripts" / "python.exe"
        cmd = [
            str(pyw), "-m", "uvicorn",
            "contentops.dashboard.server:app",
            "--host", "127.0.0.1",
            "--port", str(DASHBOARD_PORT),
        ]
        try:
            # Redirect output to a log file so the subprocess is fully silent
            log_path = ROOT / "data" / "dashboard.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            fp = log_path.open("a", encoding="utf-8")
            self.proc = subprocess.Popen(
                cmd, cwd=str(ROOT),
                stdout=fp, stderr=fp, stdin=subprocess.DEVNULL,
            )
            log("INFO", f"dashboard started pid={self.proc.pid}")
        except Exception as ex:
            log("ERROR", f"failed to start dashboard: {ex}")

    def is_running(self) -> bool:
        if self.proc is None:
            return False
        return self.proc.poll() is None

    def is_responding(self) -> bool:
        """Probe :4008 health endpoint — true if dashboard is actually serving."""
        try:
            with urllib.request.urlopen(DASHBOARD_URL + "api/health", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def stop(self) -> None:
        if not self.is_running():
            return
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log("INFO", "dashboard stopped")
        except Exception as ex:
            log("WARN", f"dashboard stop error: {ex}")


# ── Tray icon + menu ────────────────────────────────────────────────────────
def _build_icon_image(status: str):
    """Generate a 64x64 PNG with a colored dot per status."""
    from PIL import Image, ImageDraw
    color_map = {
        "running": (74, 222, 128, 255),   # green
        "paused":  (212, 168, 67, 255),   # gold
        "stopped": (248, 113, 113, 255),  # red
        "boot":    (138, 150, 164, 255),  # muted
    }
    bg = (15, 20, 25, 255)  # Your Brand slate
    fg = color_map.get(status, color_map["boot"])
    img = Image.new("RGBA", (64, 64), bg)
    d = ImageDraw.Draw(img)
    # Outer ring (gold accent)
    d.ellipse((4, 4, 60, 60), outline=(212, 168, 67, 255), width=3)
    # Inner status dot
    d.ellipse((18, 18, 46, 46), fill=fg)
    # "M" mark in the center (Your Brand)
    try:
        d.text((22, 17), "M", fill=(15, 20, 25, 255))
    except Exception:
        pass
    return img


def run_tray() -> int:
    """Main tray-app entry point. Blocks until Quit is selected."""
    import pystray

    dashboard = DashboardProcess()
    dashboard.start()

    # The icon is reassigned via `icon.icon = ...` when state changes; this
    # closure pattern lets the menu handlers refer to the same icon object.
    icon = pystray.Icon(
        "contentops",
        _build_icon_image("boot"),
        title="ContentOps (booting...)",
    )

    def open_dashboard(_=None, __=None):
        webbrowser.open(DASHBOARD_URL)

    def on_run(_=None, __=None):
        start(reason="tray: RUN clicked")
        refresh_icon()

    def on_pause_30(_=None, __=None):
        pause_for_minutes(30, reason="tray: PAUSE 30m clicked")
        refresh_icon()

    def on_pause_1h(_=None, __=None):
        pause_for_minutes(60, reason="tray: PAUSE 1h clicked")
        refresh_icon()

    def on_pause_indef(_=None, __=None):
        pause_indefinitely(reason="tray: PAUSE indefinite clicked")
        refresh_icon()

    def on_stop_state(_=None, __=None):
        stop(reason="tray: STOP clicked")
        refresh_icon()

    def on_quit(_=None, __=None):
        log("INFO", "Quit clicked — stopping dashboard + exiting")
        dashboard.stop()
        icon.stop()

    def refresh_icon():
        try:
            state = read_state()
            status = state.get("status", "running")
            running = dashboard.is_running()
            health = dashboard.is_responding() if running else False
            label = {"running": "🟢 RUNNING", "paused": "🟡 PAUSED",
                     "stopped": "🔴 STOPPED"}.get(status, "?")
            health_label = "dashboard up" if health else ("dashboard booting…" if running else "dashboard DOWN")
            icon.title = f"ContentOps — {label} — {health_label}"
            icon.icon = _build_icon_image(status if health else "boot")
        except Exception as ex:
            log("WARN", f"refresh_icon error: {ex}")

    # Background thread keeps the icon's title + color synced with state +
    # dashboard health every 10s.
    def poll_loop():
        while True:
            refresh_icon()
            time.sleep(10)

    threading.Thread(target=poll_loop, daemon=True).start()

    # Menu — order matches operator's "natural" expectations
    icon.menu = pystray.Menu(
        pystray.MenuItem("Open Dashboard", open_dashboard, default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("▶ Resume / RUN", on_run),
        pystray.MenuItem("⏸ Pause 30 min", on_pause_30),
        pystray.MenuItem("⏸ Pause 1 hour", on_pause_1h),
        pystray.MenuItem("⏸ Pause indefinitely", on_pause_indef),
        pystray.MenuItem("⏹ STOP", on_stop_state),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit ContentOps", on_quit),
    )

    log("INFO", "tray app starting")
    icon.run()  # blocks until icon.stop()
    log("INFO", "tray app exited")
    return 0


# ── Autostart shortcut installer ────────────────────────────────────────────
def install_autostart() -> int:
    """Drop a shortcut into shell:startup so ContentOps launches at every logon.

    The shortcut targets pythonw.exe so there's no CMD window at all.
    """
    try:
        import pythoncom  # noqa: F401
        from win32com.client import Dispatch
    except ImportError:
        # pywin32 not installed; install it
        log("INFO", "installing pywin32 (one-time for autostart shortcut)")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "pywin32"],
            capture_output=True,
        )
        try:
            from win32com.client import Dispatch
        except ImportError as ex:
            print(f"ERROR: pywin32 install failed: {ex}", file=sys.stderr)
            return 2

    startup_dir = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup_dir.mkdir(parents=True, exist_ok=True)
    link_path = startup_dir / "ContentOps.lnk"

    pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pyw.exists():
        pyw = ROOT / ".venv" / "Scripts" / "python.exe"

    shell = Dispatch("WScript.Shell")
    sc = shell.CreateShortcut(str(link_path))
    sc.TargetPath = str(pyw)
    sc.Arguments = "-m contentops.tray_app"
    sc.WorkingDirectory = str(ROOT)
    sc.IconLocation = str(pyw) + ",0"
    sc.WindowStyle = 7  # minimized — pythonw is already invisible but belt-and-braces
    sc.Description = "ContentOps tray launcher — auto-start at logon"
    sc.Save()

    print(f"OK — autostart shortcut written: {link_path}")
    log("INFO", f"autostart shortcut created at {link_path}")
    return 0


def uninstall_autostart() -> int:
    startup_dir = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    link_path = startup_dir / "ContentOps.lnk"
    try:
        link_path.unlink()
        print(f"OK — removed autostart shortcut: {link_path}")
        return 0
    except FileNotFoundError:
        print("nothing to remove — no shortcut found")
        return 0
    except Exception as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="contentops.tray_app")
    ap.add_argument("--install-autostart", action="store_true",
                    help="Create a shortcut in shell:startup so ContentOps launches at every logon")
    ap.add_argument("--uninstall-autostart", action="store_true",
                    help="Remove the autostart shortcut")
    ap.add_argument("--start-now", action="store_true",
                    help="With --install-autostart: also start the tray app right now")
    args = ap.parse_args()

    if args.uninstall_autostart:
        return uninstall_autostart()

    if args.install_autostart:
        rc = install_autostart()
        if rc != 0:
            return rc
        if args.start_now:
            return run_tray()
        return 0

    return run_tray()


if __name__ == "__main__":
    raise SystemExit(main())
