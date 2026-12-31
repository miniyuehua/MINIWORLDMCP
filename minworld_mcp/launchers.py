"""Portable launcher .bat generation.

Works for both a repo checkout and a pip-installed package: scripts are generated into
``<runtime>/tools`` using the current interpreter path, so no machine-specific absolute
paths live in the repository.

UAC elevation drops custom environment variables (``MW_RUNTIME_DIR``, ``PYTHONPATH`` …).
Each generated ``.bat`` therefore writes a small ``<stem>.env.cmd`` companion next to itself
and re-``call``s it after self-elevation, guaranteeing the elevated helper shares the exact
runtime directory and package of the MCP process that generated it.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .config import PACKAGE_DIR, REPO_ROOT, RUNTIME_DIR, ensure_runtime_dirs, get_config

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


def launcher_env_path(kind: str) -> Path:
    return launcher_dir() / f"start_{_stem(kind)}.env.cmd"


def ensure_launcher_bat(kind: str, idle_timeout: int = 14400, max_seconds: int = 28800) -> Path:
    """Create/refresh a self-elevating launcher batch file and return its path."""
    if kind not in _LAUNCHERS:
        raise ValueError(f"未知启动器类型: {kind}")
    label, module, desc = _LAUNCHERS[kind]
    path = launcher_bat_path(kind)
    env_path = launcher_env_path(kind)
    py = str(Path(sys.executable).resolve())
    pkg_parent = str(PACKAGE_DIR.parent)

    env_lines = [
        f'set "MW_RUNTIME_DIR={RUNTIME_DIR}"',
        f'set "PYTHONPATH={pkg_parent}"',
    ]
    cfg = {}
    try:
        cfg = get_config()
    except Exception:
        pass
    for key, env_name in (("game_install_dir", "MW_GAME_INSTALL_DIR"), ("game_data_dir", "MW_GAME_DATA_DIR")):
        val = os.environ.get(env_name) or (cfg.get(key) if isinstance(cfg, dict) else "") or ""
        if val and env_name == "MW_GAME_INSTALL_DIR":
            env_lines.append(f'set "{env_name}={val}"')
    env_path.write_text("\r\n".join(env_lines) + "\r\n", encoding=_bat_encoding(), errors="replace")

    cwd = str(REPO_ROOT) if (REPO_ROOT / "pyproject.toml").exists() else str(Path.home())
    ps_path = str(path).replace("'", "''")
    lines = [
        "@echo off",
        "setlocal",
        f'call "{env_path}"',
        f"REM MiniWorld MCP {desc}.",
        "REM Double-click to self-elevate via UAC, or right-click Run as administrator.",
        "REM Only for explicit user execution; never launched by the MCP server itself.",
        "net session >nul 2>&1",
        "if errorlevel 1 (",
        "  echo [MiniWorld MCP] Requesting administrator privileges via UAC...",
        f'  powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath \'{ps_path}\' -Verb RunAs"',
        "  exit /b 0",
        ")",
        f'call "{env_path}"',
        f'cd /d "{cwd}"',
        f"echo [MiniWorld MCP] Starting {label} ({desc})...",
        f'"{py}" -m {module} --idle-timeout {int(idle_timeout)} --max-seconds {int(max_seconds)}',
        "pause",
    ]
    path.write_text("\r\n".join(lines) + "\r\n", encoding=_bat_encoding(), errors="replace")
    return path


def resolve_launcher_bat(kind: str) -> Path:
    """Path shown to the user: generated runtime bat (exact interpreter + shared runtime env).

    The static repo tools/*.bat copies rely on .venv or PATH python and cannot preserve a
    custom MW_RUNTIME_DIR across UAC, so user-facing hints always point at the generated copy.
    """
    return ensure_launcher_bat(kind)
