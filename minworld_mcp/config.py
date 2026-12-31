"""Paths and persistent configuration for the MiniWorld MCP bridge.

Portability rules:
- All machine-specific locations are resolved at runtime (repo checkout / installed package / env vars).
- No absolute paths are hard-coded in source or resources.
- ``MW_RUNTIME_DIR`` / ``MW_MCP_ROOT`` / ``MW_GAME_INSTALL_DIR`` / ``MW_GAME_DATA_DIR`` override defaults;
  environment variables always win over ``runtime/config.json``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent


def _looks_like_checkout(path: Path) -> bool:
    return (path / "pyproject.toml").exists() or (path / "server.py").exists()


def _default_runtime_dir() -> Path:
    env = os.environ.get("MW_RUNTIME_DIR")
    if env:
        return Path(env).expanduser().resolve()
    if _looks_like_checkout(PACKAGE_DIR.parent):
        return PACKAGE_DIR.parent / "runtime"
    # Installed via pip: keep writable data outside site-packages.
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / ".local" / "share"
    return base / "MiniWorldMCP" / "runtime"


# 源码 / 可编辑安装时的工程根目录；pip 安装后回退到包目录（只读资源都随包分发）
REPO_ROOT = Path(os.environ.get("MW_MCP_ROOT") or (
    PACKAGE_DIR.parent if _looks_like_checkout(PACKAGE_DIR.parent) else PACKAGE_DIR
)).expanduser().resolve()
RUNTIME_DIR = _default_runtime_dir()
# 随包资源（pip 安装后同样可用，不依赖仓库顶层目录）
RESOURCE_DIR = PACKAGE_DIR / "resources"
NATIVE_DIR = PACKAGE_DIR / "native"
PROFILE_PATH = RESOURCE_DIR / "resource_import.default.json"
RUNTIME_PROFILE_PATH = RUNTIME_DIR / "resource_import.json"
CONFIG_PATH = RUNTIME_DIR / "config.json"

DEFAULT_GAME_DATA_DIR = Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / "miniworddata112" / "data"
# 留空表示由 launcher 自动探测（注册表卸载项 + 常见安装目录）；也可用 MW_GAME_INSTALL_DIR 或 config 指定
DEFAULT_GAME_INSTALL_DIR = ""


def portable_state_dir() -> Path:
    """Per-user shared state directory independent of MW_RUNTIME_DIR.

    The elevated native helper and the (possibly differently-isolated) MCP server both mirror
    and search ``native_bridge.json`` / ``native_helper.json`` here, so differing MW_RUNTIME_DIR
    values between shells never strand them from each other.
    """
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / ".local" / "share"
    return base / "MiniWorldMCP"


def ensure_runtime_dirs() -> None:
    for p in (RUNTIME_DIR, RUNTIME_DIR / "screenshots", RUNTIME_DIR / "models"):
        p.mkdir(parents=True, exist_ok=True)


def default_config() -> dict[str, Any]:
    return {
        "poll_interval": 0.25,
        "batch_per_tick": 150,
        "window_title": "迷你世界",
        "window_process_names": ["MiniGameApp.exe", "iworldpc.exe", "MicroMiniNew.exe"],
        "game_data_dir": str(Path(os.environ.get("MW_GAME_DATA_DIR", str(DEFAULT_GAME_DATA_DIR)))),
        "game_install_dir": str(os.environ.get("MW_GAME_INSTALL_DIR") or DEFAULT_GAME_INSTALL_DIR),
        "profile_path": str(RUNTIME_PROFILE_PATH if RUNTIME_PROFILE_PATH.exists() else PROFILE_PATH),
        "http_token": os.environ.get("MW_MCP_HTTP_TOKEN", ""),
        "audit_log": True,
        "result_summary_chars": 4000,
        "input_helper_idle_timeout": 14400,
        "official_mcp_url": os.environ.get("MW_OFFICIAL_MCP_URL", "http://127.0.0.1:7800/mcp"),
    }


ENV_OVERRIDES = {
    "MW_GAME_DATA_DIR": "game_data_dir",
    "MW_GAME_INSTALL_DIR": "game_install_dir",
}


def get_config() -> dict[str, Any]:
    ensure_runtime_dirs()
    cfg = default_config()
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 环境变量优先级最高（AI 外壳可通过 env 注入隔离目录，覆盖磁盘 config.json）
    for env_key, cfg_key in ENV_OVERRIDES.items():
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]
    return cfg


_ALLOWED_CONFIG_SCHEMA: dict[str, tuple[type, tuple[float, float] | None]] = {
    "poll_interval": ((int, float), (0.02, 5.0)),  # type: ignore[dict-item]
    "batch_per_tick": (int, (1, 5000)),
    "window_title": (str, None),
    "window_process_names": (list, None),
    "game_data_dir": (str, None),
    "game_install_dir": (str, None),
    "profile_path": (str, None),
    "http_token": (str, None),
    "audit_log": (bool, None),
    "result_summary_chars": (int, (500, 100000)),
    "input_helper_idle_timeout": (int, (60, 86400)),
    "official_mcp_url": (str, None),
    "official_owid": (int, (1, 10**18)),
}


def update_config(updates: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(updates, dict):
        raise ValueError("updates 必须是对象（dict）")
    unknown = [k for k in updates if k not in _ALLOWED_CONFIG_SCHEMA]
    if unknown:
        raise ValueError(f"不支持的配置键: {unknown}；允许的配置键: {sorted(_ALLOWED_CONFIG_SCHEMA)}")
    clean: dict[str, Any] = {}
    for k, v in updates.items():
        typ, bounds = _ALLOWED_CONFIG_SCHEMA[k]
        # bool 是 int 的子类，数值型参数拒绝布尔值
        if isinstance(v, bool) and typ is not bool and typ != list:
            raise ValueError(f"配置 {k} 类型错误：不接受布尔值")
        if not isinstance(v, typ):
            raise ValueError(f"配置 {k} 类型错误：期望 {typ}，收到 {type(v)}")
        if isinstance(v, str) and k in ("window_title", "game_data_dir") and not v.strip():
            raise ValueError(f"配置 {k} 不能为空字符串")
        if bounds is not None:
            lo, hi = bounds
            if v < lo or v > hi:
                raise ValueError(f"配置 {k} 超出范围 [{lo}, {hi}]：{v}")
        clean[k] = v

    cfg = get_config()
    cfg.update(clean)
    ensure_runtime_dirs()
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg
