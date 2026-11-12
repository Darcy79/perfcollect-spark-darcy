@echo off
setlocal
title PerfCollect-CN
if "%~1"=="--harmony-diagnostics" goto harmony_diagnostics
if "%~1"=="--browser" goto browser_workspace
if not exist "%~dp0PerfCollect.exe" goto browser_workspace
"%~dp0PerfCollect.exe"
exit /b

:browser_workspace
rem Use a prepared iOS environment for the same public workspace when present.
rem The backend launcher validates it before starting; no automatic installation.
if defined PERFCOLLECT_IOS_PYTHON goto ios_workspace
if defined PERFCOLLECT_IOS_SOURCE goto ios_workspace
if exist "%LOCALAPPDATA%\PerfCollect\runtimes\ios-py312\ready.sha256" goto ios_workspace
if exist "%~dp0platforms\ios\.venv-ios\Scripts\python.exe" goto ios_workspace
cd /d "%~dp0collector"

rem --- locate uv (PATH only; no private-path fallback, portable on any machine) ---
set "UV=uv"
where uv >nul 2>nul
if errorlevel 1 (
  echo [ERROR] uv not found in PATH.
  echo         Install uv:  pip install uv   or   https://docs.astral.sh/uv/
  echo         Or use system Python directly:  python main.py --web
  pause
  exit /b 1
)

rem --- browser auto-open now handled by main.py itself (waits for server,
rem     avoids opening a tab before the service is up / duplicate tabs) ---

echo.
echo ==================================================
echo  PerfCollect-CN  : prepare, collect and view reports
echo  Workspace   : prefer port 8080; actual address shown below
echo  History     : open from the page, no phone needed
echo  Data saved  : output directory  (jsonl + html)
echo  Prepare     : connect phone and choose USB / Wi-Fi in the page
echo  Stop        : stop in page; Ctrl+C exits when idle
echo ==================================================
echo.
rem --- --with openpyxl: only "export XLSX" needs it; uv fetches it on first run
rem     (keeps zip distribution zero-setup; CSV / HTML export need nothing extra) ---
"%UV%" run --no-project --with openpyxl python main.py --web

goto finished

:ios_workspace
cd /d "%~dp0"
echo [INFO] Starting public workspace with the prepared iOS environment.
echo [INFO] Close older PerfCollect workspaces; use the new address shown below.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_ios_workspace.ps1"
goto finished

:harmony_diagnostics
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
  echo [ERROR] uv not found in PATH.
  pause
  exit /b 1
)
uv run --no-project python collector/harmony_scenario_probe.py

:finished
set "LAUNCH_EXIT=%ERRORLEVEL%"
pause
endlocal & exit /b %LAUNCH_EXIT%
