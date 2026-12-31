@echo off
setlocal
REM MiniWorld MCP native_bridge launcher (repo convenience copy).
REM Prefer the runtime-generated launcher (launchers.resolve_launcher_bat) when using a custom MW_RUNTIME_DIR.
REM Double-click to self-elevate via UAC, or right-click Run as administrator.
if not "%~1"=="" set "MW_RUNTIME_DIR=%~1"
net session >nul 2>&1
if errorlevel 1 (
  echo [MiniWorld MCP] Requesting administrator privileges via UAC...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '%MW_RUNTIME_DIR%' -Verb RunAs"
  exit /b 0
)
set "ROOT=%~dp0.."
cd /d "%ROOT%"
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONPATH=%ROOT%"
echo [MiniWorld MCP] Starting native bridge helper (127.0.0.1 only, injects mw_bridge.dll into MiniGameApp.exe)...
"%PY%" -m minworld_mcp.native_helper --idle-timeout 14400 --max-seconds 28800
pause
