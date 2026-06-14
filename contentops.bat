@echo off
REM ContentOps launcher - kills any old instance, starts fresh, opens browser.
REM Double-click this to start. Double-click contentops-stop.bat to stop.

setlocal EnableDelayedExpansion

REM -- Model cache routing (keeps everything off C:\) --------------------------
set "MODELS_ROOT=models"
set "HF_HOME=models\hf"
set "HF_HUB_CACHE=models\hf"
set "TRANSFORMERS_CACHE=models\hf"
set "TORCH_HOME=models\torch_cache"
set "WAN2GP_MODELS_DIR=models\wan2gp"

REM -- Chrome profile for ContentOps publishing.
REM    2026-05-12: switched from hardcoded profile-directory ("Profile 11") to
REM    email-based auto-discovery so the script survives Chrome renumbering
REM    profiles after a delete/recreate. The PS1 reads Chrome's Local State
REM    and finds the profile whose user_name matches CONTENTOPS_CHROME_EMAIL.
REM    Set CONTENTOPS_CHROME_PROFILE to override with an explicit directory name.
if "%CONTENTOPS_CHROME_EMAIL%"=="" set "CONTENTOPS_CHROME_EMAIL=you@example.com"
REM 2026-06-02 (operator): social sessions live in the yourbrand profile = Profile 11.
REM Pin it explicitly so the launcher targets the profile that has X/IG/LinkedIn/YT.
REM (Log into all platforms ONCE in your real Profile-11 Chrome; sessions then persist.)
if "%CONTENTOPS_CHROME_PROFILE%"=="" set "CONTENTOPS_CHROME_PROFILE=Profile 11"

if not exist "%~dp0logs" mkdir "%~dp0logs"

echo.
echo  ContentOps - starting...
echo.

REM -- Kill any old ContentOps server on port 4008 -----------------------------
for /f "tokens=5" %%a in ('netstat -aon ^| findstr "127.0.0.1:4008 "') do (
  if not "%%a"=="0" (
    taskkill /PID %%a /F >nul 2>&1
  )
)
timeout /t 1 /nobreak >nul

REM -- Start llama-server (LLM backend) -----------------------------------------
REM 2026-05-28 — FIX FOR "LLM: DOWN" red badge. The dashboard's /api/health probes
REM http://localhost:8080/v1/models (per .env LLM_BASE_URL). If llama-server
REM isn't running, the badge stays red AND the agentic OODA loop falls back to
REM Gemini (free tier 20 req/day — exhausts mid-day).
REM
REM Previous behavior: assumed Startup\llama-server.bat already ran at logon.
REM But if that startup task failed (Chrome update / restart without re-login /
REM accidentally killed) llama-server stays down silently. Now we preflight.
powershell -NoProfile -Command "try{(iwr http://127.0.0.1:8080/v1/models -TimeoutSec 1 -UseBasicParsing).StatusCode}catch{exit 1}" >nul 2>&1
if errorlevel 1 (
  if exist ".\bin\llama-server.bat" (
    echo  llama-server down -- launching from .\bin\llama-server.bat ...
    powershell -NoProfile -Command "Start-Process '.\bin\llama-server.bat' -WindowStyle Hidden"
    REM Give llama-server a moment to bind the port. Model load is ~3-8s on
    REM RTX 4060 Laptop (Qwen3-8B-Q4_K_M.gguf, 5GB VRAM).
    timeout /t 5 /nobreak >nul
  ) else (
    echo  WARN: llama-server.bat not found at .\bin\ -- LLM features
    echo        will fall back to Gemini API. Dashboard badge will show LLM: DOWN.
  )
) else (
  echo  llama-server already up on :8080 -- LLM backend healthy.
)

REM -- Start Wan2GP (optional - skip if not installed) -------------------------
if exist "%~dp0services\wan2gp\.venv\Scripts\pythonw.exe" (
  powershell -NoProfile -Command "try{(iwr http://localhost:9200/health -TimeoutSec 1 -UseBasicParsing).StatusCode}catch{exit 1}" >nul 2>&1
  if errorlevel 1 (
    powershell -NoProfile -Command "Start-Process '%~dp0services\wan2gp\.venv\Scripts\pythonw.exe' -ArgumentList '%~dp0services\wan2gp\server.py' -WindowStyle Hidden -RedirectStandardOutput '%~dp0logs\wan2gp.out.log' -RedirectStandardError '%~dp0logs\wan2gp.err.log'"
  )
)

REM -- Start F5-TTS voice service on :9101 (SisterProject identity voice) --------------
REM 2026-06-05 FIX: the launcher previously started the RETIRED sisterproject_tts
REM (Chatterbox, :9100). The live engine is services/f5_tts (:9101) — voiceover.py
REM warm-starts it on demand, but starting it here means the first render of the
REM day doesn't eat the ~90s cold start. Health-guarded so we never double-bind.
if exist "%~dp0services\f5_tts\.venv\Scripts\pythonw.exe" (
  if exist "%~dp0services\f5_tts\server.py" (
    powershell -NoProfile -Command "try{(iwr http://localhost:9101/health -TimeoutSec 1 -UseBasicParsing).StatusCode}catch{exit 1}" >nul 2>&1
    if errorlevel 1 (
      echo  Starting F5-TTS voice service on :9101 ...
      powershell -NoProfile -Command "Start-Process '%~dp0services\f5_tts\.venv\Scripts\pythonw.exe' -ArgumentList '%~dp0services\f5_tts\server.py' -WorkingDirectory '%~dp0services\f5_tts' -WindowStyle Hidden -RedirectStandardOutput '%~dp0logs\f5_tts.out.log' -RedirectStandardError '%~dp0logs\f5_tts.err.log'"
    ) else (
      echo  F5-TTS already up on :9101 -- voice backend healthy.
    )
  )
)

REM -- Start ContentOps dashboard on :4008 -------------------------------------
powershell -NoProfile -Command "Start-Process '%~dp0.venv\Scripts\pythonw.exe' -ArgumentList '-m','uvicorn','contentops.dashboard.server:app','--host','127.0.0.1','--port','4008','--log-level','warning' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '%~dp0logs\dashboard.out.log' -RedirectStandardError '%~dp0logs\dashboard.err.log'"

REM -- Wait up to 30s for the dashboard to respond (cold-start is ~2-5s) -------
REM 2026-05-11 fix: poll the root path `/` instead of `/api/health`. `/api/health`
REM calls llm_health() which (pre-fix) could hang 60s on an unreachable LLM. The
REM root path is a static HTML response that returns immediately. The dashboard's
REM actual readiness is the same either way -- if uvicorn answers `/` it has
REM completed startup and the /api/* routes are also wired.
echo  Waiting for dashboard...
set /a tries=0
:wait
timeout /t 1 /nobreak >nul
set /a tries+=1
powershell -NoProfile -Command "try{(iwr http://localhost:4008/ -TimeoutSec 3 -UseBasicParsing).StatusCode}catch{exit 1}" >nul 2>&1
if not errorlevel 1 goto :ready
if %tries% lss 30 goto :wait
goto :dashboard_failed

:dashboard_failed
echo.
echo  ============================================================
echo   DASHBOARD FAILED TO START in 30 seconds.
echo   Last 30 lines of dashboard.err.log:
echo  ============================================================
if exist "%~dp0logs\dashboard.err.log" (
  powershell -NoProfile -Command "Get-Content '%~dp0logs\dashboard.err.log' -Tail 30"
) else (
  echo   ^(no err log written - pythonw may have crashed before logging^)
)
echo.
echo  ============================================================
echo   Re-run with console attached to see the error:
echo     %~dp0.venv\Scripts\python.exe -m uvicorn contentops.dashboard.server:app --host 127.0.0.1 --port 4008 --log-level debug
echo  ============================================================
echo.
echo  Opening social platform tabs anyway so the browser stack still works...
goto :open_platforms

:ready
echo  Dashboard is running at http://localhost:4008

REM -- DEDICATED bot Chrome (2026-06-02, operator chose). browser-profiles/master
REM    is a SEPARATE user-data-dir, so the bot Chrome runs ALONGSIDE the everyday
REM    Chrome with zero lock conflict — we NEVER close the operator's browser.
REM    CONTENTOPS_USE_DEDICATED_CHROME=1 (in .env) routes session.py to the
REM    dedicated profile. open_platform_tabs() auto-launches it on :9222 if down
REM    and opens all 6 platform tabs. Sessions persist after a one-time login.
set "CONTENTOPS_USE_DEDICATED_CHROME=1"
echo  Launching dedicated bot Chrome + opening all platform tabs (alongside your Chrome)...
"%~dp0.venv\Scripts\python.exe" -c "import sys; sys.path.insert(0,r'%~dp0'); from contentops.social.session import open_platform_tabs; print(open_platform_tabs())" 2>nul

REM -- Open dashboard URL EXPLICITLY in Chrome (not the OS-default browser).
REM 2026-05-12: was `start "" url` which opens in the OS default browser. If
REM the user's default is Edge/Firefox the dashboard would open OUTSIDE the
REM ContentOps Chrome we just launched. Now we route to chrome.exe directly;
REM Chrome's single-instance behavior re-uses the already-running window.
set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
if exist "%CHROME_EXE%" (
  start "" "%CHROME_EXE%" "http://localhost:4008"
) else (
  start "" "http://localhost:4008"
)

REM -- Open all social platform tabs in ContentOps Chrome ----------------------
REM Bluesky dropped 2026-04-28 - see contentops/social/session.py header comment.
:open_platforms
echo.
echo  Opening social platform tabs (X, Instagram, LinkedIn, TikTok, YouTube Studio, Threads)...
powershell -NoProfile -Command "Start-Process '%~dp0.venv\Scripts\pythonw.exe' -ArgumentList '-m','contentops.social.session','x','instagram','linkedin','tiktok','youtube-studio','threads' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '%~dp0logs\social-tabs.out.log' -RedirectStandardError '%~dp0logs\social-tabs.err.log'"

:end
echo.
echo  ============================================================
echo   ContentOps started successfully
echo  ============================================================
echo.
echo   Dashboard:  http://localhost:4008
echo   Logs:       %~dp0logs\dashboard.out.log
echo   Stop:       contentops-stop.bat
echo.
echo   Platforms:  X  Instagram  LinkedIn  TikTok  YouTube  Threads (brand: @yourbrand)
echo   Sign-in:    Once in ContentOps Chrome - sessions persist automatically.
echo               All platforms = you@example.com Chrome profile
echo               (resolved at runtime to whichever Profile-N Chrome assigned)
echo.
echo   Schedule:   ContentOps-Hourly-Pipeline   (scrape + score + script)
echo               ContentOps-Production-Pickup (render queued + auto-post)
echo               ContentOps-Creator-Harvest   (daily 3am)
echo.
echo  ============================================================
echo   Press any key to close this window. Services keep running.
echo  ============================================================
pause >nul
