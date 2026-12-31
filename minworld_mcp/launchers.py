"""Portable launcher .bat generation.

Works for both a repo checkout and a pip-installed package: scripts are generated into
``<runtime>/tools`` using the current interpreter path, so no machine-specific absolute
paths live in the repository.
"""
from __future__ import annotations

import sys
from pathlib import Path

from .config import REPO_ROOT, RUNTIME_DIR, ensure_runtime_dirs

_LAUNCHERS: dict[str, tuple[str, str, str]] = {
    "input_helper": (
        "input helper",
        "minworld_mcp.input_helper",
        "whitelist input helper (127.0.0.1 only, closes on window close or Ctrl+C)",
    ),
    "native_helper": (
        "native bridge helper",
        "minworld_mcp.native_helper",
        "injects the bundled mw_bridge.dll into MiniGameApp.exe (dev mode only, 127.0.0.1 only)",
    ),
}


def _bat_encoding() -> str:
    return "mbcs" if sys.platform == "win32" else "utf-8"


# File names follow the user-facing repo launcher names (tools/start_native_bridge_admin.bat).
_FILE_STEMS = {"native_helper": "native_bridge"}


def _stem(kind: str) -> str:
    return _FILE_STEMS.get(kind, kind)


def launcher_dir() -> Path:
    ensure_runtime_dirs()
    p = RUNTIME_DIR / "tools"
    p.mkdir(parents=True, exist_ok=True)
    return p


def launcher_bat_path(kind: str) -> Path:
    if kind not in _LAUNCHERS:
        raise ValueError(f"未知启动器类型: {kind}")
    return launcher_dir() / f"start_{_stem(kind)}_admin.bat"


def ensure_launcher_bat(kind: str, idle_timeout: int = 14400, max_seconds: int = 28800) -> Path:
    """Create/refresh a self-elevating launcher batch file and return its path."""
    if kind not in _LAUNCHERS:
        raise ValueError(f"未知启动器类型: {kind}")
    label, module, desc = _LAUNCHERS[kind]
    path = launcher_bat_path(kind)
    py = str(Path(sys.executable).resolve())
    cwd = str(REPO_ROOT)
    lines = [
        "@echo off",
        "setlocal",
        f"REM MiniWorld MCP {desc}.",
        "REM Double-click to self-elevate via UAC, or right-click Run as administrator.",
        "REM Only for explicit user execution; never launched by the MCP server itself.",
        "net session >nul 2>&1",
        "if errorlevel 1 (",
        "  echo [MiniWorld MCP] Requesting administrator privileges via UAC...",
        "  powershell -NoProfile -ExecutionPolicy Bypass -Command \"Start-Process -FilePath '%~f0' -Verb RunAs\"",
        "  exit /b 0",
        ")",
        f'cd /d "{cwd}"',
        f"echo [MiniWorld MCP] Starting {label} ({desc})...",
        f'"{py}" -m {module} --idle-timeout {int(idle_timeout)} --max-seconds {int(max_seconds)}',
        "pause",
    ]
    path.write_text("\r\n".join(lines) + "\r\n", encoding=_bat_encoding(), errors="replace")
    return path


def prefer_repo_launcher(kind: str) -> Path | None:
    """Repo checkout keeps user-facing copies under <repo>/tools; prefer them when present."""
    tracked = REPO_ROOT / "tools" / f"start_{_stem(kind)}_admin.bat"
    return tracked if tracked.exists() else None


def resolve_launcher_bat(kind: str) -> Path:
    """Path shown to the user: repo tools/ copy when present, else freshly generated runtime copy."""
    return prefer_repo_launcher(kind) or ensure_launcher_bat(kind)
