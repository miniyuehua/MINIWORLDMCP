@echo off
setlocal
REM MiniWorld MCP input helper - right-click this file and choose 'Run as administrator'.
cd /d "D:\Project\MIINIWORLD\MINIWORLDMCP"
net session >nul 2>&1
if errorlevel 1 (
  echo [MiniWorld MCP] Please right-click this .bat file and select 'Run as administrator'.
  pause
  exit /b 1
)
echo [MiniWorld MCP] Starting whitelist input helper (127.0.0.1 only, closes on window close or Ctrl+C)...
"D:\Project\MIINIWORLD\MINIWORLDMCP\.venv\Scripts\python.exe" -m minworld_mcp.input_helper --idle-timeout 14400 --max-seconds 28800
pause
