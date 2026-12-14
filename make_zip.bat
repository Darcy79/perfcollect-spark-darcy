@echo off
setlocal
title PerfCollect-CN - make share zip
cd /d "%~dp0"

echo ==================================================
echo  PerfCollect-CN  : 打包分发 zip（替代 exe / 安装包）
echo ==================================================
echo.

rem --- 发布前体检：Codex 沙箱可能给目录/exe 打上 Low 完整性标签，
rem     低完整的 exe 会被 SmartScreen 拦下，这里先体检并自动修复 ---
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\checks\fix_integrity.ps1"
if errorlevel 1 (
  echo [ERROR] 完整性体检未通过，已中止打包。
  pause
  exit /b 1
)
echo.

rem --- prefer uv (auto-provisions Python); fall back to system python ---
where uv >nul 2>nul
if not errorlevel 1 (
  uv run --no-project python tools\make_zip.py %*
  goto :done
)

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] 需要 uv 或 python：
  echo         pip install uv      ^(或^)  https://docs.astral.sh/uv/
  pause
  exit /b 1
)

python tools\make_zip.py %*

:done
echo.
pause
endlocal
