@echo off
setlocal
REM MiniWorld MCP input helper - double-click to self-elevate via UAC, or right-click Run as administrator.
REM Only for explicit user execution; never launched by the MCP server itself.
net session >nul 2>&1
if errorlevel 1 (
  echo [MiniWorld MCP] Requesting administrator privileges via UAC...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)
cd /d "D:\Project\MIINIWORLD\MINIWORLDMCP"
echo [MiniWorld MCP] Starting whitelist input helper (127.0.0.1 only, closes on window close or Ctrl+C)...
"D:\Project\MIINIWORLD\MINIWORLDMCP\.venv\Scripts\python.exe" -m minworld_mcp.input_helper --idle-timeout 14400 --max-seconds 28800
pause
