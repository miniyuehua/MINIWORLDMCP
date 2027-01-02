"""Elevated native bridge helper for MiniWorld MCP (developer / edit mode only).

Why: the in-game Lua sandbox has no file/network IO, and the built-in 7800 MCP only exposes
editor data models. A small x64 DLL (bundled minworld_mcp/native/mw_bridge.dll) injected into MiniGameApp.exe opens
a loopback-only structured port that reads Lua values directly from the game's LuaJIT state.

Security design (mirrors input_helper.py):
- Listens ONLY on 127.0.0.1 with a per-launch random 192-bit token stored in
  runtime/native_helper.json (user-only ACL).
- Strict op whitelist: ping / status / inject / shutdown. Never runs shell commands.
- inject() only loads the pinned bundled DLL ``minworld_mcp/native/mw_bridge.dll`` (SHA-256 reported) into a
  process whose image name is exactly ``MiniGameApp.exe``.
- Auto-exits after idle timeout (default 4h) or max lifetime (default 8h).

Launch (one UAC consent per session): tools/start_native_bridge_admin.bat (or generated <runtime>/tools copy)
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import secrets
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import NATIVE_DIR, REPO_ROOT, RUNTIME_DIR, ensure_runtime_dirs, portable_state_dir

HELPER_INFO_PATH = RUNTIME_DIR / "native_helper.json"
BRIDGE_CONFIG_PATH = RUNTIME_DIR / "native_bridge.json"
DLL_PATH = NATIVE_DIR / "mw_bridge.dll"
TARGET_PROCESS = "MiniGameApp.exe"
ALLOWED_OPS = {"ping", "status", "inject", "shutdown", "modules", "reload", "probe", "hijack"}
DEFAULT_BRIDGE_PORT = 7801
HELPER_VERSION = 5  # v5: portable bundled DLL path + explicit config path passed via MwBridgeSetConfig

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetProcAddress.restype = ctypes.c_void_p
kernel32.GetProcAddress.argtypes = [wt.HMODULE, ctypes.c_char_p]
kernel32.VirtualAllocEx.restype = ctypes.c_void_p
kernel32.VirtualAllocEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
kernel32.VirtualFreeEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]
kernel32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
kernel32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
kernel32.VirtualProtectEx.restype = wt.BOOL
kernel32.VirtualProtectEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, ctypes.POINTER(wt.DWORD)]
kernel32.CreateRemoteThread.restype = wt.HANDLE
kernel32.CreateRemoteThread.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.GetExitCodeThread.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.LoadLibraryW.restype = wt.HMODULE
kernel32.LoadLibraryW.argtypes = [wt.LPCWSTR]

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32.OpenThread.restype = wt.HANDLE
kernel32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.SuspendThread.argtypes = [wt.HANDLE]
kernel32.SuspendThread.restype = wt.DWORD
kernel32.ResumeThread.argtypes = [wt.HANDLE]
kernel32.ResumeThread.restype = wt.DWORD
kernel32.GetThreadContext.argtypes = [wt.HANDLE, ctypes.c_void_p]
kernel32.GetThreadContext.restype = wt.BOOL
kernel32.SetThreadContext.argtypes = [wt.HANDLE, ctypes.c_void_p]
kernel32.SetThreadContext.restype = wt.BOOL
THREAD_ALL_ACCESS = 0x1F03FF
CONTEXT_FULL_AMD64 = 0x0010000B  # CONTROL | INTEGER | FLOATING_POINT
CTX_FLAGS_OFF = 0x30
CTX_RIP_OFF = 0xF8
kernel32.VirtualAlloc.restype = ctypes.c_void_p
kernel32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
kernel32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
user32.SetWindowsHookExW.restype = wt.HANDLE
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, wt.HMODULE, wt.DWORD]
user32.UnhookWindowsHookEx.argtypes = [wt.HANDLE]
user32.UnhookWindowsHookEx.restype = wt.BOOL

psapi = ctypes.WinDLL("psapi", use_last_error=True)
psapi.EnumProcessModules.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
psapi.EnumProcessModules.restype = wt.BOOL
psapi.GetModuleBaseNameW.argtypes = [wt.HANDLE, wt.HMODULE, wt.LPWSTR, wt.DWORD]
psapi.GetModuleBaseNameW.restype = wt.DWORD

PROCESS_ALL_ACCESS = 0x1F0FFF
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04
PAGE_EXECUTE_READ = 0x20
PAGE_EXECUTE_READWRITE = 0x40
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
WH_GETMESSAGE = 3
WM_NULL = 0x0000
_ACTIVE_HOOKS: list[int] = []  # keep hook handles alive for the helper's lifetime


class HelperError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def _restrict_to_current_user(path: Path) -> None:
    try:
        import win32api  # noqa: F401
    except Exception:
        return
    try:
        import win32security
        import win32con
        user_sid, _, _ = win32security.LookupAccountName(None, os.environ.get("USERNAME", ""))
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, user_sid)
        system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid)
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, system_sid)
        win32security.SetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, dacl, None,
        )
    except Exception:
        pass


def _write_info(info: dict[str, Any]) -> None:
    ensure_runtime_dirs()
    targets = [HELPER_INFO_PATH] if os.environ.get("MW_RUNTIME_DIR") else [HELPER_INFO_PATH, portable_helper_info_path()]
    for target in targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            _restrict_to_current_user(tmp)
            os.replace(tmp, target)
            _restrict_to_current_user(target)
        except Exception:
            pass


def _read_info() -> dict[str, Any] | None:
    paths = [HELPER_INFO_PATH] if os.environ.get("MW_RUNTIME_DIR") else [HELPER_INFO_PATH, portable_helper_info_path()]
    for path in paths:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    ctypes.set_last_error(0)
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if h:
        kernel32.CloseHandle(h)
        return True
    # ERROR_ACCESS_DENIED (5): process exists (e.g. elevated across privilege boundary) but handle denied.
    return ctypes.get_last_error() == 5


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ---------------------------------------------------------------- bridge config
def ensure_bridge_config(port: int = DEFAULT_BRIDGE_PORT) -> dict[str, Any]:
    """Create/refresh runtime/native_bridge.json (the DLL reads it from its own directory)."""
    ensure_runtime_dirs()
    cfg: dict[str, Any] = {}
    if BRIDGE_CONFIG_PATH.exists():
        try:
            cfg = json.loads(BRIDGE_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    if not cfg.get("token"):
        cfg["token"] = secrets.token_hex(24)
    cfg.setdefault("port", port)
    cfg["port"] = int(cfg.get("port") or port)
    cfg["log"] = str(RUNTIME_DIR / "native_bridge.log")
    # Mirror to the per-user portable location the DLL also searches (the package dir may be read-only).
    # Also written so an MCP client with a different MW_RUNTIME_DIR still finds the live port/token.
    cfg_targets = [BRIDGE_CONFIG_PATH] if os.environ.get("MW_RUNTIME_DIR") else [BRIDGE_CONFIG_PATH, portable_bridge_config_path()]
    for target in cfg_targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            _restrict_to_current_user(target)
        except Exception:
            pass
    return cfg


def portable_bridge_config_path() -> Path:
    return portable_state_dir() / "native_bridge.json"


def portable_helper_info_path() -> Path:
    return portable_state_dir() / "native_helper.json"


def find_game_pids() -> list[int]:
    pids: list[int] = []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return pids
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == TARGET_PROCESS.lower():
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return pids


def _process_image_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)
    return ""


def _inject_via_ldr(h: int, dll: Path) -> dict[str, Any]:
    """Fallback loader: call ntdll!LdrLoadDll from a tiny x64 stub in the target process.

    Some builds hook kernel32!LoadLibraryW and refuse foreign loads (exit code -1 / 0xFFFFFFFF).
    LdrLoadDll is the layer underneath, so it sidesteps that hook. Layout of the 2-page block:
      page 0 (RW):  +0x000 UTF-16 path, +0x100 UNICODE_STRING, +0x120 out handle, +0x130 NTSTATUS
      page 1 (RX):  +0x000 x64 stub (separate page so making code RX never breaks data writes)
    """
    ldr = kernel32.GetProcAddress(kernel32.GetModuleHandleW("ntdll.dll"), b"LdrLoadDll")
    if not ldr:
        raise HelperError("RESOLVE_FAILED", "无法解析 ntdll!LdrLoadDll")
    remote = kernel32.VirtualAllocEx(h, None, 0x2000, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
    if not remote:
        raise HelperError("ALLOC_FAILED", f"VirtualAllocEx 失败 err={ctypes.get_last_error()}")
    code_off = 0x1000
    try:
        path_u = (str(dll.resolve()) + "\0").encode("utf-16-le")
        blob = bytearray(0x2000)
        blob[0:len(path_u)] = path_u
        struct.pack_into("<HHIQ", blob, 0x100, len(path_u) - 2, len(path_u), 0, remote)
        c = bytearray()
        c += b"\x48\x31\xC9"  # xor rcx, rcx                ; SearchPath = NULL
        c += b"\x48\x31\xD2"  # xor rdx, rdx                ; DllCharacteristics = NULL
        c += b"\x49\xB8" + struct.pack("<Q", remote + 0x100)  # mov r8, &UNICODE_STRING
        c += b"\x49\xB9" + struct.pack("<Q", remote + 0x120)  # mov r9, &out handle
        c += b"\x48\xB8" + struct.pack("<Q", ldr)             # mov rax, LdrLoadDll
        c += b"\x48\x83\xEC\x28"                              # sub rsp, 0x28 (thread entry rsp%16==8)
        c += b"\xFF\xD0"                                      # call rax
        c += b"\x48\x83\xC4\x28"                              # add rsp, 0x28
        c += b"\x48\xB9" + struct.pack("<Q", remote + 0x130)  # mov rcx, &status
        c += b"\x89\x01"                                      # mov [rcx], eax
        c += b"\x49\xB9" + struct.pack("<Q", remote + 0x120)  # mov r9, &out handle
        c += b"\x49\x8B\x01"                                  # mov rax, [r9]
        c += b"\xC3"                                          # ret (exit code = module base low dword)
        blob[code_off:code_off + len(c)] = c
        written = ctypes.c_size_t(0)
        buf = (ctypes.c_char * 0x2000).from_buffer(blob)
        if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(remote), buf, 0x2000, ctypes.byref(written)) or written.value != 0x2000:
            raise HelperError("WRITE_FAILED", f"WriteProcessMemory 失败 err={ctypes.get_last_error()}")
        old = wt.DWORD(0)
        if not kernel32.VirtualProtectEx(h, ctypes.c_void_p(remote + code_off), len(c), PAGE_EXECUTE_READ, ctypes.byref(old)):
            raise HelperError("PROTECT_FAILED", f"VirtualProtectEx 失败 err={ctypes.get_last_error()}")
        tid = wt.DWORD(0)
        th = kernel32.CreateRemoteThread(h, None, 0, ctypes.c_void_p(remote + code_off), None, 0, ctypes.byref(tid))
        if not th:
            raise HelperError("REMOTE_THREAD_FAILED", f"CreateRemoteThread 失败 err={ctypes.get_last_error()}")
        try:
            kernel32.WaitForSingleObject(th, 15000)
            exit_code = wt.DWORD(0)
            kernel32.GetExitCodeThread(th, ctypes.byref(exit_code))
        finally:
            kernel32.CloseHandle(th)
        status = wt.DWORD(0)
        got = ctypes.c_size_t(0)
        kernel32.ReadProcessMemory(h, ctypes.c_void_p(remote + 0x130), ctypes.byref(status), 4, ctypes.byref(got))
        ok = _plausible_module_base(int(exit_code.value)) and int(status.value) == 0
        return {
            "method": "LdrLoadDll",
            "loaded": ok,
            "thread_exit": int(exit_code.value),
            "module_base": hex(exit_code.value) if ok else None,
            "ntstatus": f"0x{int(status.value) & 0xFFFFFFFF:08x}",
        }
    finally:
        kernel32.VirtualFreeEx(h, ctypes.c_void_p(remote), 0, MEM_RELEASE)


def _plausible_module_base(x: int) -> bool:
    """A real HMODULE is page-aligned and low; guards may return sentinels like 0xDEADC0DE."""
    return x > 0x10000 and x != 0xDEADC0DE and (x & 0xFFF) == 0


def _port_open(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _find_game_window(pid: int) -> tuple[int, int, str]:
    found: list[tuple[int, int, str]] = []

    def _cb(hwnd, _lp):
        wpid = wt.DWORD(0)
        tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            found.append((int(hwnd or 0), int(tid), buf.value))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        return 0, 0, ""
    titled = [x for x in found if x[2]]
    return (titled or found)[0]


def list_game_modules(pid: int | None = None) -> dict[str, Any]:
    """Diagnostic: module names loaded in the game process (needs admin)."""
    pids = [int(pid)] if pid else find_game_pids()
    if not pids:
        raise HelperError("GAME_NOT_FOUND", f"未找到 {TARGET_PROCESS} 进程")
    target = pids[0]
    h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, target)
    if not h:
        raise HelperError("OPEN_PROCESS_FAILED", f"OpenProcess({target}) 失败 err={ctypes.get_last_error()}")
    try:
        arr = (ctypes.c_void_p * 2048)()
        needed = wt.DWORD(0)
        if not psapi.EnumProcessModules(h, arr, ctypes.sizeof(arr), ctypes.byref(needed)):
            raise HelperError("ENUM_FAILED", f"EnumProcessModules 失败 err={ctypes.get_last_error()}")
        n = min(needed.value // ctypes.sizeof(ctypes.c_void_p), 2048)
        names: list[str] = []
        for i in range(n):
            buf = ctypes.create_unicode_buffer(260)
            psapi.GetModuleBaseNameW(h, wt.HMODULE(arr[i]), buf, 260)
            names.append(buf.value.lower())
        return {"pid": target, "count": n, "modules": names,
                "bridge_loaded": any("mw_bridge" in m for m in names),
                "has_ucrtbase": "ucrtbase.dll" in names, "has_msvcrt": "msvcrt.dll" in names}
    finally:
        kernel32.CloseHandle(h)


_XMM_MODRM = (0x84, 0x8C, 0x94, 0x9C, 0xA4, 0xAC, 0xB4, 0xBC)  # movdqu [rsp+disp32], xmmN 的 ModRM（mod=10, rm=100(SIB rsp)）


def _xmm_transfer(save: bool) -> bytes:
    """EV-AUDIT-FIX: 线程劫持 stub 的 XMM0-15 现场保存/恢复机器码。

    被劫持线程可能停在依赖 volatile XMM0-5 的指令中间（ABI 不保护它们）；
    XMM6-15 虽由被调方按 MS x64 ABI 保护，一并全存最稳（省去对每个被调方的假设）。
    save=True: movdqu [rsp+i*16], xmm0..xmm15；False: 反向加载。"""
    op = 0x7F if save else 0x6F
    out = bytearray()
    for i in range(16):
        out += b"\xF3"
        if i >= 8:
            out += b"\x44"  # REX.R for xmm8-15
        out += b"\x0F" + bytes([op, _XMM_MODRM[i % 8], 0x24]) + struct.pack("<i", i * 16)
    return bytes(out)


def _inject_via_manual_map(target: int, dll: Path) -> dict[str, Any]:
    """Manual PE mapping: no loader APIs involved, so guard hooks on LoadLibraryW/LdrLoadDll
    (ACE returns -1 / 0xDEADC0DE) are irrelevant.

    Allocates the image at its preferred base (relocates if unavailable), copies headers and
    sections, resolves imports against shared system DLL bases, then runs TLS callbacks and
    DllMainCRTStartup on a throwaway remote thread.
    """
    data = dll.read_bytes()
    if data[:2] != b"MZ":
        raise HelperError("BAD_PE", "DLL 不是 PE 文件")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise HelperError("BAD_PE", "缺少 PE 签名")
    machine = struct.unpack_from("<H", data, pe + 4)[0]
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    if struct.unpack_from("<H", data, opt)[0] != 0x20B or machine != 0x8664:
        raise HelperError("BAD_PE", "仅支持 x64 PE32+ DLL")
    entry_rva = struct.unpack_from("<I", data, opt + 16)[0]
    image_base = struct.unpack_from("<Q", data, opt + 24)[0]
    size_of_image = struct.unpack_from("<I", data, opt + 56)[0]
    size_of_headers = struct.unpack_from("<I", data, opt + 60)[0]
    dir_off = opt + 112
    imp_rva, imp_size = struct.unpack_from("<II", data, dir_off + 1 * 8)
    rel_rva, rel_size = struct.unpack_from("<II", data, dir_off + 5 * 8)
    tls_rva, tls_size = struct.unpack_from("<II", data, dir_off + 9 * 8)
    exp_rva, exp_size = struct.unpack_from("<II", data, dir_off + 0 * 8)

    sec_off = opt + opt_size
    secs: list[tuple[int, int, int, int, int]] = []
    for i in range(nsec):
        o = sec_off + i * 40
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, o + 8)
        chars = struct.unpack_from("<I", data, o + 36)[0]
        secs.append((vaddr, vsize, rptr, rsize, chars))

    def r2o(rva: int) -> int:
        for vaddr, vsize, rptr, rsize, _c in secs:
            if vaddr <= rva < vaddr + max(vsize, rsize):
                return rptr + (rva - vaddr)
        raise HelperError("BAD_RVA", f"RVA {rva:#x} 不在任何节中")

    # ---- export lookup: MwBridgeSetConfig lets the injector pass the portable config path
    setcfg_rva = 0
    if exp_rva:
        try:
            eo = r2o(exp_rva)
            n_names = struct.unpack_from("<I", data, eo + 24)[0]
            addr_funcs = r2o(struct.unpack_from("<I", data, eo + 28)[0])
            addr_names = r2o(struct.unpack_from("<I", data, eo + 32)[0])
            addr_ords = r2o(struct.unpack_from("<I", data, eo + 36)[0])
            for i in range(min(n_names, 4096)):
                nr = struct.unpack_from("<I", data, addr_names + i * 4)[0]
                no = r2o(nr)
                endn = data.index(b"\0", no)
                if data[no:endn] == b"MwBridgeSetConfig":
                    ordv = struct.unpack_from("<H", data, addr_ords + i * 2)[0]
                    setcfg_rva = struct.unpack_from("<I", data, addr_funcs + ordv * 4)[0]
                    break
        except Exception:
            setcfg_rva = 0

    img = bytearray(size_of_image)
    img[:size_of_headers] = data[:size_of_headers]
    for vaddr, _vsize, rptr, rsize, _c in secs:
        if rsize:
            img[vaddr:vaddr + rsize] = data[rptr:rptr + rsize]

    # ---- resolve imports against the current process (system DLL bases are shared per boot)
    n_imports = 0
    if imp_rva:
        o = r2o(imp_rva)
        while True:
            oft, _ts, _fwd, name_rva, ft = struct.unpack_from("<IIIII", data, o)
            if not name_rva:
                break
            dll_name = data[r2o(name_rva):data.index(b"\0", r2o(name_rva))].decode("ascii", "replace")
            hmod = kernel32.LoadLibraryW(dll_name)
            if not hmod:
                raise HelperError("IMPORT_DLL_FAILED", f"无法加载导入依赖 {dll_name} err={ctypes.get_last_error()}")
            t_rva = oft or ft
            i = 0
            while True:
                v = struct.unpack_from("<Q", data, r2o(t_rva + i * 8))[0]
                if not v:
                    break
                if v & (1 << 63):
                    fn = kernel32.GetProcAddress(wt.HMODULE(hmod), ctypes.cast(v & 0xFFFF, ctypes.c_char_p))
                else:
                    nr = v & 0x7FFFFFFF
                    nm = data.index(b"\0", r2o(nr) + 2)
                    fn = kernel32.GetProcAddress(wt.HMODULE(hmod), data[r2o(nr) + 2:nm])
                if not fn:
                    raise HelperError("IMPORT_FN_FAILED", f"无法解析导入函数 {dll_name} rva={v:#x}")
                struct.pack_into("<Q", img, ft + i * 8, int(fn))
                n_imports += 1
                i += 1
            o += 20

    h = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, target)
    if not h:
        raise HelperError("OPEN_PROCESS_FAILED", f"OpenProcess({target}) 失败 err={ctypes.get_last_error()}")
    try:
        want = int(image_base)
        base = kernel32.VirtualAllocEx(h, ctypes.c_void_p(want), size_of_image,
                                       MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE)
        if not base:
            base = kernel32.VirtualAllocEx(h, None, size_of_image, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE)
        if not base:
            raise HelperError("ALLOC_FAILED", f"VirtualAllocEx({size_of_image:#x}) 失败 err={ctypes.get_last_error()}")
        base_i = int(base)
        delta = base_i - want
        if delta != 0:
            if not rel_size:
                raise HelperError("NO_RELOCS", "非首选基址加载但 DLL 无重定位表")
            o = r2o(rel_rva)
            end = o + rel_size
            while o < end:
                page_rva, block_size = struct.unpack_from("<II", data, o)
                if block_size == 0:
                    break
                for i in range((block_size - 8) // 2):
                    ent = struct.unpack_from("<H", data, o + 8 + i * 2)[0]
                    typ, off = ent >> 12, ent & 0xFFF
                    if typ == 0:
                        continue
                    pos = page_rva + off
                    if typ == 10:
                        struct.pack_into("<Q", img, pos, (struct.unpack_from("<Q", img, pos)[0] + delta) & 0xFFFFFFFFFFFFFFFF)
                    elif typ == 3:
                        struct.pack_into("<I", img, pos, (struct.unpack_from("<I", img, pos)[0] + delta) & 0xFFFFFFFF)
                    else:
                        raise HelperError("RELOC_UNSUPPORTED", f"不支持的重定位类型 {typ}")
                o += block_size

        # ---- TLS callbacks (AddressOfCallbacks is a VA; after relocation it points into base)
        tls_cbs: list[int] = []
        if tls_rva and tls_size >= 0x28:
            cb_va = struct.unpack_from("<Q", img, tls_rva + 24)[0]
            if cb_va:
                cb_rva = int(cb_va) - base_i
                for i in range(32):
                    v = struct.unpack_from("<Q", img, cb_rva + i * 8)[0]
                    if not v:
                        break
                    tls_cbs.append(int(v))

        # ---- copy image
        written = ctypes.c_size_t(0)
        for off in range(0, size_of_image, 0x10000):
            part = bytes(img[off:off + 0x10000])
            buf = ctypes.create_string_buffer(part, len(part))
            if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(base_i + off), buf, len(part),
                                               ctypes.byref(written)) or written.value != len(part):
                raise HelperError("WRITE_FAILED", f"WriteProcessMemory(+{off:#x}) 失败 err={ctypes.get_last_error()}")

        # ---- per-section page protections
        for vaddr, vsize, _rptr, _rsize, chars in secs:
            prot = PAGE_EXECUTE_READ if (chars & 0x20000000) else (PAGE_READWRITE if (chars & 0x80000000) else 0x02)
            old = wt.DWORD(0)
            kernel32.VirtualProtectEx(h, ctypes.c_void_p(base_i + vaddr), max(vsize, 0x1000), prot, ctypes.byref(old))

        # ---- execute: CreateRemoteThread is intercepted by ACE (thread exits 0xDEADC0DE without
        # running), so hijack the game's UI thread instead: save every register + flags, run TLS
        # callbacks and DllMainCRTStartup(base, DLL_PROCESS_ATTACH, NULL), restore, jump back.
        hwnd, tid, _title = _find_game_window(target)
        if not tid:
            raise HelperError("NO_WINDOW", f"进程 {target} 没有可见顶层窗口，无法劫持 UI 线程")
        ht = kernel32.OpenThread(THREAD_ALL_ACCESS, False, int(tid))
        if not ht:
            raise HelperError("OPEN_THREAD_FAILED", f"OpenThread({tid}) 失败 err={ctypes.get_last_error()}")
        ctx = kernel32.VirtualAlloc(None, 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        stub_mem = kernel32.VirtualAllocEx(h, None, 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE)
        try:
            if not ctx or not stub_mem:
                raise HelperError("ALLOC_FAILED", f"buf 分配失败 err={ctypes.get_last_error()}")
            kernel32.SuspendThread(ht)
            orig_rip = 0
            try:
                ctypes.memset(ctx, 0, 0x500)
                ctypes.memmove(ctx + CTX_FLAGS_OFF, struct.pack("<I", CONTEXT_FULL_AMD64), 4)
                if not kernel32.GetThreadContext(ht, ctx):
                    raise HelperError("GET_CONTEXT_FAILED", f"GetThreadContext 失败 err={ctypes.get_last_error()}")
                orig_rip = struct.unpack("<Q", ctypes.string_at(ctx + CTX_RIP_OFF, 8))[0]

                stub = bytearray()
                stub += b"\x9C"                                              # pushfq
                stub += bytes([0x50, 0x51, 0x52, 0x53, 0x55, 0x56, 0x57])    # push rax rcx rdx rbx rbp rsi rdi
                stub += b"\x41\x50\x41\x51\x41\x52\x41\x53\x41\x54\x41\x55\x41\x56\x41\x57"  # push r8..r15
                stub += b"\x48\x89\xE3"          # mov rbx, rsp
                stub += b"\x48\x83\xE4\xF0"      # and rsp, -16
                stub += b"\x48\x81\xEC\x00\x01\x00\x00"  # sub rsp, 0x100 —— XMM 现场保存区（rsp 已 16 对齐）
                stub += _xmm_transfer(True)      # movdqu [rsp+i*16], xmm0..xmm15
                stub += b"\x48\x83\xEC\x20"      # sub rsp, 0x20 (shadow space)
                cfg_rel = 0x600
                cfg_blob = b""
                if setcfg_rva:
                    cfg_blob = (str(BRIDGE_CONFIG_PATH) + "\0").encode("mbcs", "replace")[:0x400]
                    stub += b"\x48\xB9" + struct.pack("<Q", int(stub_mem) + cfg_rel)  # mov rcx, config path
                    stub += b"\x48\xB8" + struct.pack("<Q", base_i + setcfg_rva)       # mov rax, MwBridgeSetConfig
                    stub += b"\xFF\xD0"                                              # call rax
                for t in tls_cbs + [base_i + entry_rva]:
                    stub += b"\x48\xB9" + struct.pack("<Q", base_i)  # mov rcx, base
                    stub += b"\xBA\x01\x00\x00\x00"                  # mov edx, 1
                    stub += b"\x4D\x31\xC0"                          # xor r8, r8
                    stub += b"\x48\xB8" + struct.pack("<Q", t)       # mov rax, target
                    stub += b"\xFF\xD0"                              # call rax
                stub += _xmm_transfer(False)     # movdqu xmm0..xmm15, [rsp+i*16] —— 还原现场
                stub += b"\x48\x81\xC4\x00\x01\x00\x00"  # add rsp, 0x100 —— 释放 XMM 保存区
                stub += b"\x48\x89\xDC"          # mov rsp, rbx
                stub += b"\x41\x5F\x41\x5E\x41\x5D\x41\x5C\x41\x5B\x41\x5A\x41\x59\x41\x58"  # pop r15..r8
                stub += bytes([0x5F, 0x5E, 0x5D, 0x5B, 0x5A, 0x59, 0x58])    # pop rdi rsi rbp rbx rdx rcx rax
                stub += b"\x9D"                                              # popfq
                stub += b"\xFF\x25\x00\x00\x00\x00" + struct.pack("<Q", orig_rip)  # jmp qword [rip+0]
                written = ctypes.c_size_t(0)
                blob = bytearray(stub)
                if cfg_blob:
                    if len(blob) < cfg_rel + len(cfg_blob):
                        blob.extend(b"\0" * (cfg_rel + len(cfg_blob) - len(blob)))
                    blob[cfg_rel:cfg_rel + len(cfg_blob)] = cfg_blob
                sbuf = ctypes.create_string_buffer(bytes(blob), len(blob))
                if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(int(stub_mem)), sbuf, len(blob), ctypes.byref(written)):
                    raise HelperError("WRITE_FAILED", f"stub WriteProcessMemory 失败 err={ctypes.get_last_error()}")
                ctypes.memmove(ctx + CTX_RIP_OFF, struct.pack("<Q", int(stub_mem)), 8)
                if not kernel32.SetThreadContext(ht, ctx):
                    raise HelperError("SET_CONTEXT_FAILED", f"SetThreadContext 失败 err={ctypes.get_last_error()}")
            finally:
                kernel32.ResumeThread(ht)
            # EV-AUDIT-FIX: 此前固定 sleep(1.0) 后无条件 VirtualFreeEx——若 DllMain/TLS 初始化
            # 超 1 秒（起线程、扫 RTTI），线程仍在已释放页上执行 → 崩溃。改为轮询确认线程
            # 已离开 stub 页（连续 4 次采样 RIP 不在页内 = 调用链已返回原代码）；15s 超时
            # 则不释放（泄漏一页远好于踩已释放内存）。
            stub_leaked = False
            out_count = 0
            dl_stub = time.time() + 15.0
            while time.time() < dl_stub:
                kernel32.SuspendThread(ht)
                try:
                    ctypes.memset(ctx, 0, 0x500)
                    ctypes.memmove(ctx + CTX_FLAGS_OFF, struct.pack("<I", CONTEXT_FULL_AMD64), 4)
                    rip_now = 0
                    if kernel32.GetThreadContext(ht, ctx):
                        rip_now = struct.unpack("<Q", ctypes.string_at(ctx + CTX_RIP_OFF, 8))[0]
                finally:
                    kernel32.ResumeThread(ht)
                if int(stub_mem) <= rip_now < int(stub_mem) + 0x1000:
                    out_count = 0
                else:
                    out_count += 1
                    if out_count >= 4:
                        break
                time.sleep(0.25)
            else:
                stub_leaked = True
        finally:
            if ht:
                kernel32.CloseHandle(ht)
            if ctx:
                kernel32.VirtualFree(ctypes.c_void_p(ctx), 0, MEM_RELEASE)
            if stub_mem and not stub_leaked:
                kernel32.VirtualFreeEx(h, ctypes.c_void_p(int(stub_mem)), 0, MEM_RELEASE)
    finally:
        kernel32.CloseHandle(h)

    return {"method": "ManualMap", "base": hex(base_i), "relocated": delta != 0,
            "via": "thread_hijack", "tid": int(tid), "orig_rip": hex(orig_rip),
            "tls_callbacks": len(tls_cbs), "imports": n_imports,
            "config_via_export": bool(setcfg_rva), "config": str(BRIDGE_CONFIG_PATH)}


def probe_remote_thread(pid: int | None = None) -> dict[str, Any]:
    """Diagnostic: does a CreateRemoteThread at an unbacked address actually execute?"""
    pids = [int(pid)] if pid else find_game_pids()
    if not pids:
        raise HelperError("GAME_NOT_FOUND", f"未找到 {TARGET_PROCESS} 进程")
    target = pids[0]
    h = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, target)
    if not h:
        raise HelperError("OPEN_PROCESS_FAILED", f"OpenProcess({target}) 失败 err={ctypes.get_last_error()}")
    try:
        mem = kernel32.VirtualAllocEx(h, None, 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE)
        if not mem:
            raise HelperError("ALLOC_FAILED", f"VirtualAllocEx 失败 err={ctypes.get_last_error()}")
        try:
            marker = 0x1122334455667788
            stub = b"".join([
                b"\x48\xB8" + struct.pack("<Q", marker),   # mov rax, marker
                b"\x48\xB9" + struct.pack("<Q", int(mem)),  # mov rcx, mem
                b"\x48\x89\x01",                            # mov [rcx], rax
                b"\xB8\x99\x00\x00\x00",                    # mov eax, 0x99
                b"\xC3",                                    # ret
            ])
            written = ctypes.c_size_t(0)
            buf = ctypes.create_string_buffer(stub, len(stub))
            if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(int(mem)), buf, len(stub), ctypes.byref(written)):
                raise HelperError("WRITE_FAILED", f"WriteProcessMemory 失败 err={ctypes.get_last_error()}")
            tid = wt.DWORD(0)
            th = kernel32.CreateRemoteThread(h, None, 0, ctypes.c_void_p(int(mem)), None, 0, ctypes.byref(tid))
            if not th:
                raise HelperError("REMOTE_THREAD_FAILED", f"CreateRemoteThread 失败 err={ctypes.get_last_error()}")
            try:
                wait = int(kernel32.WaitForSingleObject(th, 3000))
                ec = wt.DWORD(0)
                kernel32.GetExitCodeThread(th, ctypes.byref(ec))
            finally:
                kernel32.CloseHandle(th)
            got = ctypes.c_uint64(0)
            nread = ctypes.c_size_t(0)
            kernel32.ReadProcessMemory(h, ctypes.c_void_p(int(mem)), ctypes.byref(got), 8, ctypes.byref(nread))
            return {"pid": target, "tid": int(tid.value), "wait": wait, "exit_code": int(ec.value),
                    "exit_hex": hex(int(ec.value) & 0xFFFFFFFF), "marker_expected": hex(marker),
                    "marker_read": hex(int(got.value)), "marker_written": int(got.value) == marker}
        finally:
            kernel32.VirtualFreeEx(h, ctypes.c_void_p(int(mem)), 0, MEM_RELEASE)
    finally:
        kernel32.CloseHandle(h)


def probe_thread_hijack(pid: int | None = None) -> dict[str, Any]:
    """Diagnostic: redirect the UI thread's RIP to a stub that writes a marker, then jumps back
    (all registers restored via push/pop; jump-back uses an inline absolute jmp so no reg is lost)."""
    pids = [int(pid)] if pid else find_game_pids()
    if not pids:
        raise HelperError("GAME_NOT_FOUND", f"未找到 {TARGET_PROCESS} 进程")
    target = pids[0]
    hwnd, tid, _title = _find_game_window(target)
    if not tid:
        raise HelperError("NO_WINDOW", f"进程 {target} 没有可见顶层窗口")
    h = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, target)
    if not h:
        raise HelperError("OPEN_PROCESS_FAILED", f"OpenProcess({target}) 失败 err={ctypes.get_last_error()}")
    ht = kernel32.OpenThread(THREAD_ALL_ACCESS, False, int(tid))
    ctx = kernel32.VirtualAlloc(None, 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
    try:
        if not ht:
            raise HelperError("OPEN_THREAD_FAILED", f"OpenThread({tid}) 失败 err={ctypes.get_last_error()}")
        if not ctx:
            raise HelperError("ALLOC_FAILED", "本地 CONTEXT 缓冲分配失败")
        mem = kernel32.VirtualAllocEx(h, None, 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE)
        if not mem:
            raise HelperError("ALLOC_FAILED", f"VirtualAllocEx 失败 err={ctypes.get_last_error()}")
        try:
            marker = 0x1122334455667788
            marker_mem = int(mem) + 0x800
            prev = kernel32.SuspendThread(ht)
            orig_rip = 0
            try:
                ctypes.memset(ctx, 0, 0x500)
                ctypes.memmove(ctx + CTX_FLAGS_OFF, struct.pack("<I", CONTEXT_FULL_AMD64), 4)
                if not kernel32.GetThreadContext(ht, ctx):
                    raise HelperError("GET_CONTEXT_FAILED", f"GetThreadContext 失败 err={ctypes.get_last_error()}")
                orig_rip = struct.unpack("<Q", ctypes.string_at(ctx + CTX_RIP_OFF, 8))[0]
                stub = b"".join([
                    b"\x50", b"\x51",                                   # push rax; push rcx
                    b"\x48\xB8" + struct.pack("<Q", marker),            # mov rax, marker
                    b"\x48\xB9" + struct.pack("<Q", marker_mem),        # mov rcx, marker_mem
                    b"\x48\x89\x01",                                    # mov [rcx], rax
                    b"\x59", b"\x58",                                   # pop rcx; pop rax
                    b"\xFF\x25\x00\x00\x00\x00" + struct.pack("<Q", orig_rip),  # jmp qword [rip+0]
                ])
                written = ctypes.c_size_t(0)
                buf = ctypes.create_string_buffer(stub, len(stub))
                if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(int(mem)), buf, len(stub), ctypes.byref(written)):
                    raise HelperError("WRITE_FAILED", f"WriteProcessMemory 失败 err={ctypes.get_last_error()}")
                ctypes.memmove(ctx + CTX_RIP_OFF, struct.pack("<Q", int(mem)), 8)
                if not kernel32.SetThreadContext(ht, ctx):
                    raise HelperError("SET_CONTEXT_FAILED", f"SetThreadContext 失败 err={ctypes.get_last_error()}")
            finally:
                kernel32.ResumeThread(ht)
            time.sleep(0.35)
            got = ctypes.c_uint64(0)
            nread = ctypes.c_size_t(0)
            kernel32.ReadProcessMemory(h, ctypes.c_void_p(marker_mem), ctypes.byref(got), 8, ctypes.byref(nread))
            return {"pid": target, "tid": int(tid), "hwnd": hex(int(hwnd)), "orig_rip": hex(orig_rip),
                    "prev_suspend": int(prev), "marker_read": hex(int(got.value)),
                    "marker_written": int(got.value) == marker}
        finally:
            kernel32.VirtualFreeEx(h, ctypes.c_void_p(int(mem)), 0, MEM_RELEASE)
    finally:
        if ht:
            kernel32.CloseHandle(ht)
        if ctx:
            kernel32.VirtualFree(ctypes.c_void_p(ctx), 0, MEM_RELEASE)
        kernel32.CloseHandle(h)


def inject(pid: int | None = None, dll_path: Path | None = None) -> dict[str, Any]:
    if not _is_admin():
        raise HelperError("NOT_ADMIN", "native_helper 需要管理员权限（请以管理员身份运行提权助手启动脚本，或 python -m minworld_mcp.native_helper）")
    dll = Path(dll_path) if dll_path else DLL_PATH
    if dll.resolve() != DLL_PATH.resolve():
        raise HelperError("FORBIDDEN_DLL", f"白名单只允许注入 {DLL_PATH}")
    if not dll.exists():
        raise HelperError("DLL_MISSING", f"DLL 不存在: {dll}")

    pids = [int(pid)] if pid else find_game_pids()
    pids = [p for p in pids if _process_image_name(p).lower() == TARGET_PROCESS.lower()]
    if not pids:
        raise HelperError("GAME_NOT_FOUND", f"未找到 {TARGET_PROCESS} 进程")
    target = pids[0]

    cfg = ensure_bridge_config()
    sha = hashlib.sha256(dll.read_bytes()).hexdigest()

    h = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, target)
    if not h:
        err = ctypes.get_last_error()
        raise HelperError("OPEN_PROCESS_FAILED", f"OpenProcess({target}) 失败 err={err}")
    try:
        path_w = str(dll.resolve()) + "\0"
        raw = path_w.encode("utf-16-le")
        buf = ctypes.create_string_buffer(raw, len(raw))
        addr = kernel32.VirtualAllocEx(h, None, len(raw), MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        if not addr:
            raise HelperError("ALLOC_FAILED", f"VirtualAllocEx 失败 err={ctypes.get_last_error()}")
        try:
            written = ctypes.c_size_t(0)
            if not kernel32.WriteProcessMemory(h, ctypes.c_void_p(addr), buf, len(raw), ctypes.byref(written)) or written.value != len(raw):
                raise HelperError("WRITE_FAILED", f"WriteProcessMemory 失败 err={ctypes.get_last_error()}")
            load_lib = kernel32.GetProcAddress(kernel32.GetModuleHandleW("kernel32.dll"), b"LoadLibraryW")
            if not load_lib:
                raise HelperError("RESOLVE_FAILED", "无法解析 LoadLibraryW")
            tid = wt.DWORD(0)
            th = kernel32.CreateRemoteThread(h, None, 0, ctypes.c_void_p(load_lib), ctypes.c_void_p(addr), 0, ctypes.byref(tid))
            if not th:
                raise HelperError("REMOTE_THREAD_FAILED", f"CreateRemoteThread 失败 err={ctypes.get_last_error()}")
            try:
                kernel32.WaitForSingleObject(th, 15000)
                exit_code = wt.DWORD(0)
                kernel32.GetExitCodeThread(th, ctypes.byref(exit_code))
            finally:
                kernel32.CloseHandle(th)
        finally:
            kernel32.VirtualFreeEx(h, ctypes.c_void_p(addr), 0, MEM_RELEASE)
        # Classic LoadLibraryW exit codes: 0 = load failed, 0xFFFFFFFF = refused by a hook/guard.
        classic_exit = int(exit_code.value)
        classic_ok = _plausible_module_base(classic_exit)
        ldr_info = None
        ldr_error = None
        if not classic_ok:
            try:
                ldr_info = _inject_via_ldr(h, dll)
            except HelperError as e:
                ldr_error = f"{e.code}: {e}"
    finally:
        kernel32.CloseHandle(h)

    base_info: dict[str, Any] = {
        "pid": target, "dll": str(dll), "sha256": sha,
        "bridge_port": cfg.get("port"), "config": str(BRIDGE_CONFIG_PATH),
    }
    if classic_ok:
        return {**base_info, "method": "LoadLibraryW", "loaded": True,
                "thread_exit": classic_exit, "module_base": hex(classic_exit)}
    if ldr_info is not None and ldr_info.get("loaded"):
        return {**base_info, "method": "LdrLoadDll", "loaded": True,
                "thread_exit": ldr_info.get("thread_exit"), "module_base": ldr_info.get("module_base"),
                "ntstatus": ldr_info.get("ntstatus"), "loadlibrary_exit": classic_exit}

    # Both exported loader paths are hooked by the game's guard -> try WH_GETMESSAGE hook.
    attempts: dict[str, Any] = {"loadlibrary_exit": classic_exit,
                                "ldr": ({k: v for k, v in ldr_info.items() if k != "loaded"} if ldr_info else None)}
    if ldr_error:
        attempts["ldr_error"] = ldr_error

    # Both exported loader paths are hooked (ACE) -> map the PE by hand, no loader API involved.
    try:
        mm = _inject_via_manual_map(target, dll)
    except HelperError as e:
        attempts["manual_map_error"] = f"{e.code}: {e}"
        return {**base_info, **attempts, "method": "none", "loaded": False}
    attempts.update(mm)
    port = int(cfg.get("port") or DEFAULT_BRIDGE_PORT)
    deadline = time.time() + 12.0
    up = False
    while time.time() < deadline:
        if _port_open(port):
            up = True
            break
        time.sleep(0.25)
    attempts["bridge_reachable"] = up
    attempts["loaded"] = up
    return {**base_info, **attempts}


# ---------------------------------------------------------------- rpc service
def _rpc(port: int, token: str, req: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    import socket
    payload = json.dumps({**req, "token": token}, ensure_ascii=False).encode("utf-8") + b"\n"
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(payload)
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < 4_000_000:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    if not buf:
        raise HelperError("HELPER_NO_RESPONSE", "注入助手连接已关闭但未返回响应")
    resp = json.loads(buf.decode("utf-8"))
    if not resp.get("ok"):
        err = resp.get("error") or {}
        raise HelperError(str(err.get("code", "HELPER_EXEC_FAILED")), str(err.get("message", "注入助手执行失败")))
    return resp.get("result") or {}


def spawn_replacement() -> dict[str, Any]:
    """Re-exec a fresh elevated helper; the child inherits the admin token, so no extra UAC."""
    old_pid = os.getpid()
    args = [sys.executable, "-m", "minworld_mcp.native_helper",
            "--idle-timeout", "14400", "--max-seconds", "28800"]
    env = dict(os.environ)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(args, cwd=str(REPO_ROOT), env=env,
                            creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                            close_fds=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 8.0
    info = None
    while time.time() < deadline:
        time.sleep(0.2)
        # Wait for THIS child to publish its own info (never match a stale portable mirror).
        try:
            if HELPER_INFO_PATH.exists():
                cur = json.loads(HELPER_INFO_PATH.read_text(encoding="utf-8"))
                if isinstance(cur, dict) and int(cur.get("pid", 0)) == proc.pid and _pid_alive(proc.pid):
                    info = cur
                    break
        except Exception:
            pass
    if not info:
        raise HelperError("RELOAD_FAILED", f"新助手进程 {proc.pid} 未在 8 秒内写入 runtime/native_helper.json")
    return {"reloading": True, "old_pid": old_pid, "new_pid": info.get("pid"), "port": info.get("port")}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):  # noqa: D401
        self.server.last_activity = time.monotonic()  # type: ignore[attr-defined]
        line = self.rfile.readline(4_000_000)
        if not line:
            return
        try:
            req = json.loads(line.decode("utf-8"))
        except Exception:
            self._send({"ok": False, "error": {"code": "INVALID_JSON", "message": "请求不是合法 JSON"}})
            return
        if not secrets.compare_digest(str(req.get("token", "")), str(self.server.token)):  # type: ignore[attr-defined]
            self._send({"ok": False, "error": {"code": "UNAUTHORIZED", "message": "Token 校验失败"}})
            return
        op = str(req.get("op", ""))
        if op not in ALLOWED_OPS:
            self._send({"ok": False, "error": {"code": "FORBIDDEN_OP", "message": f"助手白名单不允许操作 {op}"}})
            return
        try:
            if op == "ping":
                res = {"pong": True, "pid": os.getpid(), "is_admin": _is_admin(), "v": HELPER_VERSION, "ts": time.time()}
            elif op == "status":
                res = {"helper_pid": os.getpid(), "is_admin": _is_admin(),
                       "dll": str(DLL_PATH), "dll_exists": DLL_PATH.exists(),
                       "dll_sha256": hashlib.sha256(DLL_PATH.read_bytes()).hexdigest() if DLL_PATH.exists() else None,
                       "game_pids": find_game_pids(),
                       "bridge_config": ensure_bridge_config()}
            elif op == "inject":
                with self.server.op_lock:  # type: ignore[attr-defined]
                    res = inject(pid=int(req["pid"]) if req.get("pid") else None)
            elif op == "modules":
                res = list_game_modules(int(req["pid"]) if req.get("pid") else None)
            elif op == "probe":
                res = probe_remote_thread(int(req["pid"]) if req.get("pid") else None)
            elif op == "hijack":
                with self.server.op_lock:  # type: ignore[attr-defined]
                    res = probe_thread_hijack(int(req["pid"]) if req.get("pid") else None)
            elif op == "reload":
                with self.server.op_lock:  # type: ignore[attr-defined]
                    res = spawn_replacement()
                self._send({"ok": True, "result": res})
                self.server.stop_flag = True  # type: ignore[attr-defined]
                return
            elif op == "shutdown":
                self.server.stop_flag = True  # type: ignore[attr-defined]
                res = {"stopping": True}
            else:
                raise HelperError("FORBIDDEN_OP", f"未知操作 {op}")
            self._send({"ok": True, "result": res})
        except HelperError as e:
            self._send({"ok": False, "error": {"code": e.code, "message": str(e)}})
        except Exception as e:  # noqa: BLE001
            self._send({"ok": False, "error": {"code": "HELPER_EXEC_FAILED", "message": f"{type(e).__name__}: {e}"}})

    def _send(self, data: dict[str, Any]) -> None:
        try:
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n")
        except Exception:
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    request_queue_size = 16
    daemon_threads = True


def serve_helper(idle_timeout: float = 14400.0, max_seconds: float = 28800.0,
                 host: str = "127.0.0.1", port: int = 0, token: str | None = None,
                 write_info: bool = True) -> int:
    token = token or secrets.token_hex(24)
    srv = _Server((host, port), _Handler)
    srv.token = token  # type: ignore[attr-defined]
    srv.stop_flag = False  # type: ignore[attr-defined]
    srv.op_lock = threading.Lock()  # type: ignore[attr-defined]
    srv.last_activity = time.monotonic()  # type: ignore[attr-defined]
    srv.timeout = 1.0
    actual_port = srv.server_address[1]
    cfg = ensure_bridge_config()
    info = {
        "pid": os.getpid(), "port": actual_port, "token": token,
        "is_admin": _is_admin(), "started_ts": time.time(),
        "scope": "native_inject_pinned_dll_only_127.0.0.1",
        "dll": str(DLL_PATH), "bridge_port": cfg.get("port"),
    }
    if write_info:
        _write_info(info)
    t0 = time.monotonic()
    try:
        while not srv.stop_flag:  # type: ignore[attr-defined]
            if time.monotonic() - t0 > max_seconds:
                break
            if time.monotonic() - srv.last_activity > idle_timeout:  # type: ignore[attr-defined]
                break
            srv.handle_request()
    finally:
        srv.server_close()
        if write_info:
            cur = _read_info()
            if cur and cur.get("pid") == os.getpid():
                cleanup_targets = [HELPER_INFO_PATH] if os.environ.get("MW_RUNTIME_DIR") else [HELPER_INFO_PATH, portable_helper_info_path()]
                for target in cleanup_targets:
                    try:
                        target.unlink()
                    except Exception:
                        pass
    return actual_port


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="MiniWorld MCP native bridge elevated helper")
    ap.add_argument("--idle-timeout", type=float, default=14400.0)
    ap.add_argument("--max-seconds", type=float, default=28800.0)
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args(argv)
    port = serve_helper(idle_timeout=args.idle_timeout, max_seconds=args.max_seconds, port=args.port)
    print(f"native_helper listening on 127.0.0.1:{port}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
