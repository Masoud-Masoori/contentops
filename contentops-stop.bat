@echo off
REM ContentOps stop script — kills dashboard, Wan2GP, SisterProject TTS, social session browser.

echo.
echo ============================================
echo   Stopping ContentOps services
echo ============================================
echo.

echo [1/3] Stopping dashboard + Wan2GP + SisterProject TTS + social session...
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine -match 'contentops\.dashboard\.server|wan2gp.server\.py|sisterproject_tts.server\.py|contentops\.social\.session' } | ForEach-Object { Write-Host ('  kill pid='+$_.ProcessId+' '+$_.CommandLine.Substring(0,[Math]::Min(80,$_.CommandLine.Length))); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

echo.
echo [2/3] llama-server: LEAVING RUNNING (shared with SisterProject + ragx).
REM 2026-05-28 — DO NOT kill llama-server on contentops-stop. The same llama-server
REM on :8080 is consumed by ragx (CRAG critic), SisterProject runtime, and any other
REM Claude/Codex session needing local LLM. Killing it for one app breaks all
REM the others. To stop llama-server explicitly: taskkill /IM llama-server.exe /F
REM (or use Task Manager — process is a dedicated llama-server.exe, easy to spot).

echo.
echo [3/3] Verifying ports are free...
powershell -NoProfile -Command "
@(4008,9200,9100) | ForEach-Object {
    \$port = \$_
    \$conn = Get-NetTCPConnection -LocalPort \$port -ErrorAction SilentlyContinue
    if (\$conn) { Write-Host ('  WARNING: port '+\$port+' still in use by PID '+\$conn[0].OwningProcess) }
    else { Write-Host ('  OK: port '+\$port+' free') }
}"

echo.
echo ============================================
echo   Stopped. ContentOps Chrome (port 9222) left open.
echo.
echo   NOTE: scheduled tasks stay REGISTERED but SKIP while ContentOps is
echo   stopped (each script checks app_state.should_run and exits cleanly).
echo   To fully disable a task: schtasks /Change /TN ^<TaskName^> /DISABLE
echo ============================================
pause
