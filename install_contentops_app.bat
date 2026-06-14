@echo off
REM ContentOps installer — one-time setup so ContentOps feels like a real Windows app.
REM
REM Run ONCE by double-clicking this file. It will:
REM   1. Install the autostart shortcut (ContentOps will boot on every Windows logon)
REM   2. Launch the tray app right now so you see the icon next to your clock
REM
REM After this, ContentOps behaves like Slack/Spotify/Discord:
REM   - Tray icon next to clock (green = running, yellow = paused, red = stopped)
REM   - Right-click the icon for menu: Open Dashboard / RUN / PAUSE / STOP / Quit
REM   - Browser tab at http://localhost:4008/ is the visible UI
REM   - NO CMD windows ever (everything in background)
REM
REM To uninstall: run `pythonw -m contentops.tray_app --uninstall-autostart`

cd /d .
set "PYTHONIOENCODING=utf-8"
set "PYTHON=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYTHON%" set "PYTHON=%~dp0.venv\Scripts\python.exe"

echo === ContentOps app installer ===
echo Installing autostart shortcut + launching tray app...
echo.

REM Note: pythonw is silent, so we use python.exe ONCE just for visible install output,
REM then the tray app itself launches via pythonw (invisible).
".venv\Scripts\python.exe" -m contentops.tray_app --install-autostart

echo.
echo Launching the tray app NOW (look for the ContentOps icon next to your clock)...
start "" "%PYTHON%" -m contentops.tray_app

echo.
echo ===========================================================
echo  Done. From now on:
echo    - ContentOps auto-starts at every Windows logon (silent)
echo    - Tray icon is next to your clock (right-click for menu)
echo    - Dashboard: http://localhost:4008/
echo    - To stop everything: right-click tray icon -^> Quit
echo ===========================================================
pause
