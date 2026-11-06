@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if %errorlevel%==0 (
  uv run --no-project python tools\probe_harmony.py %*
) else (
  python tools\probe_harmony.py %*
)
pause

