"""MiniWorld launcher discovery, process/integrity inspection, auto-launch and window restore."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import subprocess
import time
import winreg
from pathlib import Path
from typing import Any

import win32api
import win32gui
import win32security
import win32con

from . import winops
from .config import get_config

GAME_EXE = "MiniGameApp.exe"
INNER_LAUNCHER_EXE = "iworldpc.exe"
MICRO_LAUNCHER_EXE = "MicroMiniNew.exe"

MAX_UNINSTALL_SUBKEYS = 2000  # 注册表卸载项枚举上限（仅防御性上限，正常远小于此值）
# 常见安装目录相对各盘根的布局（最后一段固定为启动器目录名；"花生搬家" 是部分第三方安装包的默认目录名）
INSTALL_DIR_HINTS: tuple[tuple[str, ...], ...] = (
    ("miniworldLauncher",),
    ("MiniWorld", "miniworldLauncher"),
    ("花生搬家", "miniworldLauncher"),
)

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.c_void_p]
_k32.Process32FirstW.restype = wt.BOOL
_k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.c_void_p]
_k32.Process32NextW.restype = wt.BOOL
_k32.CloseHandle.argtypes = [wt.HANDLE]
_k32.CloseHandle.restype = wt.BOOL


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_wchar * 260),
    ]


def integrity_level_of_pid(pid: int) -> dict[str, Any]:
    """Return integrity level SID string (e.g. S-1-16-8192 medium, S-1-16-12288 high) via pywin32."""
    try:
        h = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        try:
            tok = win32security.OpenProcessToken(h, win32con.TOKEN_QUERY)
            sid, _ = win32security.GetTokenInformation(tok, win32security.TokenIntegrityLevel)
            sid_str = win32security.ConvertSidToStringSid(sid)
            label = {
                "S-1-16-4096": "low", "S-1-16-8192": "medium", "S-1-16-8448": "medium_plus",
                "S-1-16-12288": "high", "S-1-16-16384": "system",
            }.get(sid_str, "unknown")
            return {"sid": sid_str, "label": label}
        finally:
            win32api.CloseHandle(h)
    except Exception as e:
        return {"sid": "", "label": "unreadable", "error": str(e)}


def snapshot_game_processes() -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {MICRO_LAUNCHER_EXE.lower(): [], INNER_LAUNCHER_EXE.lower(): [], GAME_EXE.lower(): []}
    snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wt.HANDLE(-1).value:
        return out
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            name = pe.szExeFile.lower()
            if name in out:
                il = integrity_level_of_pid(pe.th32ProcessID)
                out[name].append({"pid": int(pe.th32ProcessID), "name": pe.szExeFile, "il": il["label"], "il_sid": il["sid"]})
            ok = _k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return out


def _logical_drives() -> list[str]:
    """Enumerate present drive roots (e.g. ["C:/", "D:/"]); falls back to C/D/E."""
    try:
        mask = int(_k32.GetLogicalDrives())
        drives = [f"{chr(ord('A') + i)}:/" for i in range(26) if mask & (1 << i)]
        if drives:
            return drives
    except Exception:  # noqa: BLE001
        pass
    return ["C:/", "D:/", "E:/"]


def _candidate_install_dirs() -> list[Path]:
    return [Path(drive, *parts) for drive in _logical_drives() for parts in INSTALL_DIR_HINTS]


def _auto_detect_install_dir() -> Path | None:
    raw_cfg = str(get_config().get("game_install_dir") or "").strip()
    cfg_dir = Path(raw_cfg) if raw_cfg else None
    if cfg_dir and ((cfg_dir / MICRO_LAUNCHER_EXE).exists() or (cfg_dir / INNER_LAUNCHER_EXE).exists()):
        return cfg_dir
    # Registry uninstall entries (pure winreg, no external commands)
    for root, sub in [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]:
        try:
            with winreg.OpenKey(root, sub) as key:
                subkeys: list[str] = []
                try:
                    for i in range(MAX_UNINSTALL_SUBKEYS):
                        subkeys.append(winreg.EnumKey(key, i))
                except OSError:
                    pass  # end of subkeys
                for subname in subkeys:
                    try:
                        with winreg.OpenKey(key, subname) as sk:
                            try:
                                dn, _ = winreg.QueryValueEx(sk, "DisplayName")
                            except OSError:
                                dn = ""
                            if "迷你世界" in str(dn) or "miniworld" in str(dn).lower():
                                for field in ("InstallLocation", "DisplayIcon"):
                                    try:
                                        val, _ = winreg.QueryValueEx(sk, field)
                                        p = Path(str(val).strip('"')).parent if field == "DisplayIcon" else Path(str(val))
                                        if (p / MICRO_LAUNCHER_EXE).exists() or (p / INNER_LAUNCHER_EXE).exists():
                                            return p
                                    except OSError:
                                        continue
                    except OSError:
                        continue
        except OSError:
            continue
    # Common drive scan (shallow)
    for cand in _candidate_install_dirs():
        if (cand / MICRO_LAUNCHER_EXE).exists() or (cand / INNER_LAUNCHER_EXE).exists():
            return cand
    return cfg_dir if cfg_dir and cfg_dir.exists() else None


def resolve_executables(install_dir: str | None = None) -> dict[str, str]:
    base = Path(install_dir) if install_dir else _auto_detect_install_dir()
    if not base:
        return {}
    return {
        "install_dir": str(base),
        "micro_launcher": str(base / MICRO_LAUNCHER_EXE),
        "inner_launcher": str(base / INNER_LAUNCHER_EXE),
        "game_exe": str(base / GAME_EXE),
        "micro_exists": (base / MICRO_LAUNCHER_EXE).exists(),
        "inner_exists": (base / INNER_LAUNCHER_EXE).exists(),
        "game_exists": (base / GAME_EXE).exists(),
    }


def find_game_window_safe(hwnd: int | None = None) -> int | None:
    try:
        return int(winops.find_game_window(hwnd=hwnd))
    except Exception:
        return None


def is_uac_prompt_visible() -> bool:
    found = []

    def cb(h, _):
        try:
            if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770":
                t = win32gui.GetWindowText(h)
                if "用户账户控制" in t or "User Account Control" in t:
                    found.append(h)
        except Exception:
            pass

    win32gui.EnumWindows(cb, None)
    return bool(found)


def _game_cfg() -> dict[str, Any]:
    """Lazy config import (avoids circular import at module load)."""
    from .config import get_config
    return get_config()


def game_status() -> dict[str, Any]:
    procs = snapshot_game_processes()
    hwnd = find_game_window_safe()
    geo = None
    if hwnd:
        try:
            geo = winops.get_client_geometry(hwnd)
        except Exception as e:
            geo = {"error": str(e)}
    from . import native_bridge
    try:
        br = {"online": bool(native_bridge.health(timeout=1.0).get("reachable")), "via": "native_bridge"}
    except Exception as e:
        br = {"online": False, "error": str(e), "via": "native_bridge"}
    exes = resolve_executables()
    game_procs = procs[GAME_EXE.lower()]
    il_labels = sorted({p["il"] for p in game_procs})
    target_is_elevated = bool(il_labels and il_labels[0] not in ("medium", "low", "medium_plus", "unreadable")) or any(p["il"] == "high" for p in game_procs)
    return {
        "ok": True,
        "game_running": bool(game_procs),
        "game_processes": game_procs,
        "inner_launcher_processes": procs[INNER_LAUNCHER_EXE.lower()],
        "micro_launcher_processes": procs[MICRO_LAUNCHER_EXE.lower()],
        "game_window_hwnd": hwnd,
        "game_window_geometry": geo,
        "game_high_integrity": target_is_elevated,
        "uac_prompt_visible": is_uac_prompt_visible(),
        "python_is_admin": winops.python_is_admin(),
        "dpi_aware_at_init": winops.DPI_AWARE,
        "thread_dpi_v2_enforced": True,
        "lua_bridge_online": bool(br.get("online")),
        "lua_bridge": br,
        "executables": exes,
        "screen_px_size": [winops.user32.GetSystemMetrics(0), winops.user32.GetSystemMetrics(1)],
        "config": {"game_install_dir": _game_cfg().get("game_install_dir"), "window_title": _game_cfg().get("window_title")},
    }


def launch_game(install_dir: str | None = None, force: bool = False) -> dict[str, Any]:
    """Launch MiniWorld via MicroMiniNew.exe (handles login + spawns iworldpc with baseinfo)."""
    st = snapshot_game_processes()
    # MicroMiniNew.exe often stays resident in background after the game closes; only the inner
    # launcher or game body counts as "game already running". Re-launching MicroMiniNew when only
    # the resident micro launcher remains was verified on this machine to spawn iworldpc + game in ~10s.
    if not force and (st[GAME_EXE.lower()] or st[INNER_LAUNCHER_EXE.lower()]):
        return {"launched": False, "already_running": True, "processes": st}
    exes = resolve_executables(install_dir)
    launcher = exes.get("micro_launcher") if exes.get("micro_exists") else None
    if not launcher and exes.get("inner_exists"):
        launcher = exes.get("inner_launcher")
    if not launcher:
        raise FileNotFoundError(f"未找到启动器（检查 game_install_dir 配置，当前尝试目录: {exes.get('install_dir')}）。可先用 mw_update_config 设置正确的 game_install_dir。")
    p = subprocess.Popen(
        [launcher], cwd=exes["install_dir"],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200),
        close_fds=True,
    )
    return {
        "launched": True, "already_running": False, "pid": p.pid, "exe": launcher,
        "note": "已通过微端启动器拉起（自动携带登录 baseinfo 参数）。若弹出 Windows UAC 或游戏内公告/登录确认窗，请用户确认一次。",
    }


def wait_for_game_window(timeout: float = 120.0) -> tuple[int | None, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last_uac = False
    while time.monotonic() < deadline:
        hwnd = find_game_window_safe()
        if hwnd and not win32gui.IsIconic(hwnd):
            geo = winops.get_client_geometry(hwnd)
            if geo["client_size"][0] > 200 and geo["client_size"][1] > 200:
                return hwnd, {"waited_window": True, "geometry": geo}
        elif hwnd:
            return hwnd, {"waited_window": True, "iconic": True}
        last_uac = is_uac_prompt_visible()
        time.sleep(1.0)
    return find_game_window_safe(), {"waited_window": False, "timeout_sec": timeout, "uac_prompt_visible": last_uac}


def ensure_game_window(launch_if_missing: bool = True, timeout: float = 120.0) -> tuple[int | None, dict[str, Any]]:
    hwnd = find_game_window_safe()
    procs = snapshot_game_processes()
    if hwnd:
        return hwnd, {"launched_now": False, "already_present": True}
    if procs[GAME_EXE.lower()] or procs[INNER_LAUNCHER_EXE.lower()]:
        # Process exists, window not created yet -> wait
        hwnd, meta = wait_for_game_window(timeout=timeout)
        meta["launched_now"] = False
        return hwnd, meta
    if not launch_if_missing:
        return None, {"launched_now": False, "error": "game_not_running"}
    lr = launch_game()
    hwnd, meta = wait_for_game_window(timeout=timeout)
    meta.update({"launched_now": lr.get("launched", False), "launch_result": lr})
    return hwnd, meta


def restore_game_window(hwnd: int | None = None, allow_uac: bool = False, uac_timeout: float = 90.0) -> dict[str, Any]:
    """Multi-strategy window restore: direct Win32 -> Alt+Tab system switcher -> elevated helper."""
    hwnd = int(hwnd or find_game_window_safe() or 0)
    if not hwnd:
        raise RuntimeError("找不到游戏窗口（游戏尚未启动）")
    # 1) Direct Win32 restore + foreground
    try:
        winops.focus_window(hwnd)
        if not win32gui.IsIconic(hwnd) and win32gui.GetForegroundWindow() == hwnd:
            return {"restored": True, "method": "direct_win32", "hwnd": hwnd}
    except Exception:
        pass
    # 2) System Alt+Tab switcher (not blocked by UIPI, verified on this machine)
    if winops.alt_tab_to_window(hwnd):
        return {"restored": True, "method": "alt_tab_system_switcher", "hwnd": hwnd, "is_admin": winops.python_is_admin()}
    # 3) Elevated helper (ensure_helper enforces allow_uac policy before prompting UAC)
    from .input_helper import ensure_helper, helper_focus, HelperError
    try:
        _st, meta = ensure_helper(allow_uac=allow_uac, uac_timeout=uac_timeout)
        helper_focus(hwnd)
        return {"restored": True, "method": "elevated_helper", "hwnd": hwnd, "helper_meta": meta}
    except HelperError as e:
        raise RuntimeError(f"窗口恢复失败且无法启用输入小助手（{e.code}: {e}）。可直接用 Alt+Tab 手动切回游戏窗口后重试。") from e
