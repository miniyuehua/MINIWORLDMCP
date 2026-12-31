"""Elevated input helper (one UAC consent per session) for automating an elevated MiniWorld window.

Security design:
- Listens ONLY on 127.0.0.1 with a per-launch random 192-bit token (stored in a user-only ACL JSON file).
- Strict command whitelist: synthetic mouse/keyboard input, clipboard write and window focus ONLY.
  It NEVER executes shell commands, Python/Lua code, or loads arbitrary modules.
- Auto-exits after idle timeout (default 4h) or max lifetime (default 8h).
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import socketserver
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import win32api
import win32con
import win32security
import win32event
import pywintypes

from . import winops
from .config import REPO_ROOT, RUNTIME_DIR, ensure_runtime_dirs, get_config

HELPER_INFO_PATH = RUNTIME_DIR / "input_helper.json"
ALLOWED_OPS = {"ping", "focus_game", "sequence", "shutdown"}
ALLOWED_STEP_OPS = {"click", "hotkey", "key", "paste_text", "set_clipboard", "sleep_ms", "focus_game"}


class HelperError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _restrict_to_current_user(path: Path) -> None:
    """Best-effort DACL lockdown: only current user and SYSTEM can read helper token file."""
    try:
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
    tmp = HELPER_INFO_PATH.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _restrict_to_current_user(tmp)
    except Exception:
        pass
    os.replace(tmp, HELPER_INFO_PATH)
    try:
        _restrict_to_current_user(HELPER_INFO_PATH)
    except Exception:
        pass


def _read_info() -> dict[str, Any] | None:
    try:
        if HELPER_INFO_PATH.exists():
            return json.loads(HELPER_INFO_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        h = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if h:
            win32api.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def _rpc(port: int, token: str, req: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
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
        raise HelperError("HELPER_NO_RESPONSE", "输入小助手连接已关闭但未返回响应")
    resp = json.loads(buf.decode("utf-8"))
    if not resp.get("ok"):
        err = resp.get("error") or {}
        raise HelperError(str(err.get("code", "HELPER_EXEC_FAILED")), str(err.get("message", "小助手执行失败")))
    return resp.get("result") or {}


def execute_steps(steps: list[dict[str, Any]], hwnd: int | None = None) -> list[dict[str, Any]]:
    """Execute a validated input step list inside DPI V2 physical pixel context."""
    out: list[dict[str, Any]] = []
    with winops.thread_dpi_v2():
        for i, st in enumerate(steps):
            op = str(st.get("op") or "")
            if op not in ALLOWED_STEP_OPS:
                raise HelperError("INVALID_PARAMS", f"第 {i} 步包含不允许的操作: {op}")
            if op == "click":
                r = winops.click_at(
                    hwnd=hwnd, x=float(st.get("x", 0)), y=float(st.get("y", 0)),
                    normalized=bool(st.get("normalized", False)), button=str(st.get("button", "left")),
                    clicks=int(st.get("clicks", 1)), focus=bool(st.get("focus", False)),
                    space=str(st.get("space", "client_px")), strict=True,
                )
                out.append({"i": i, "op": op, "result": r})
            elif op == "hotkey":
                if hwnd and not win32gui_iconic(hwnd):
                    try:
                        winops.focus_window(hwnd)
                    except Exception:
                        pass
                winops.hotkey(str(st["combo"]))
                out.append({"i": i, "op": op, "combo": st["combo"]})
            elif op == "key":
                cnt = max(1, min(int(st.get("count", 1)), 20))
                for _ in range(cnt):
                    winops.press_key(str(st["key"]))
                    time.sleep(0.04)
                out.append({"i": i, "op": op, "key": st["key"], "count": cnt})
            elif op == "set_clipboard":
                winops.set_clipboard_text(str(st.get("text", "")))
                out.append({"i": i, "op": op, "chars": len(str(st.get("text", "")))})
            elif op == "paste_text":
                winops.set_clipboard_text(str(st.get("text", "")))
                time.sleep(0.12)
                if hwnd and not win32gui_iconic(hwnd):
                    try:
                        winops.focus_window(hwnd)
                    except Exception:
                        pass
                winops.hotkey("ctrl+v")
                out.append({"i": i, "op": op, "chars": len(str(st.get("text", "")))})
            elif op == "sleep_ms":
                ms = max(0, min(int(st.get("ms", 200)), 30000))
                time.sleep(ms / 1000.0)
                out.append({"i": i, "op": op, "ms": ms})
            elif op == "focus_game":
                h = int(hwnd or winops.find_game_window())
                winops.focus_window(h)
                out.append({"i": i, "op": op, "hwnd": h})
            time.sleep(float(st.get("after_ms", 120)) / 1000.0)
    return out


def win32gui_iconic(hwnd: int) -> bool:
    import win32gui
    try:
        return bool(win32gui.IsIconic(hwnd))
    except Exception:
        return False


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
            self._send({"ok": False, "error": {"code": "FORBIDDEN_OP", "message": f"小助手白名单不允许操作 {op}"}})
            return
        try:
            if op == "ping":
                res = {"pong": True, "pid": os.getpid(), "is_admin": winops.python_is_admin(), "ts": time.time()}
            elif op == "focus_game":
                hwnd = int(req.get("hwnd") or winops.find_game_window())
                winops.focus_window(hwnd)
                res = {"focused": True, "hwnd": hwnd}
            elif op == "sequence":
                steps = req.get("steps") or []
                if not isinstance(steps, list) or len(steps) > 500:
                    raise HelperError("INVALID_PARAMS", "steps 必须是不超过 500 项的列表")
                hwnd = int(req["hwnd"]) if req.get("hwnd") else None
                res = {"executed": len(steps), "details": execute_steps(steps, hwnd=hwnd)}
            elif op == "shutdown":
                self.server.stop_flag = True  # type: ignore[attr-defined]
                res = {"stopping": True}
            else:
                raise HelperError("FORBIDDEN_OP", f"未知操作 {op}")
            self._send({"ok": True, "result": res})
        except HelperError as e:
            self._send({"ok": False, "error": {"code": e.code, "message": str(e)}})
        except Exception as e:
            self._send({"ok": False, "error": {"code": "HELPER_EXEC_FAILED", "message": f"{type(e).__name__}: {e}"}})

    def _send(self, data: dict[str, Any]) -> None:
        try:
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n")
        except Exception:
            pass


class _Server(socketserver.TCPServer):
    allow_reuse_address = True
    request_queue_size = 16


def serve_helper(idle_timeout: float = 14400.0, max_seconds: float = 28800.0, launch_id: str = "",
                 host: str = "127.0.0.1", port: int = 0, token: str | None = None, write_info: bool = True) -> int:
    token = token or secrets.token_hex(24)
    srv = _Server((host, port), _Handler)
    srv.token = token  # type: ignore[attr-defined]
    srv.stop_flag = False  # type: ignore[attr-defined]
    srv.last_activity = time.monotonic()  # type: ignore[attr-defined]
    srv.timeout = 1.0
    actual_port = srv.server_address[1]
    info = {
        "pid": os.getpid(), "port": actual_port, "token": token, "launch_id": launch_id,
        "is_admin": winops.python_is_admin(), "started_ts": time.time(),
        "scope": "whitelist_input_only_127.0.0.1",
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
                try:
                    HELPER_INFO_PATH.unlink()
                except Exception:
                    pass
    return actual_port


def helper_status() -> dict[str, Any]:
    info = _read_info()
    if not info:
        return {"running": False, "reason": "no_info_file"}
    port, token, pid = int(info.get("port", 0)), str(info.get("token", "")), int(info.get("pid", 0))
    if not _pid_alive(pid):
        return {"running": False, "reason": "process_exited", "pid": pid}
    try:
        pong = _rpc(port, token, {"op": "ping"}, timeout=2.0)
        return {"running": True, "pid": pid, "port": port, "is_admin": pong.get("is_admin", info.get("is_admin")), "started_ts": info.get("started_ts")}
    except Exception as e:
        return {"running": False, "reason": f"ping_failed: {e}", "pid": pid}


def helper_sequence(steps: list[dict[str, Any]], hwnd: int | None = None, timeout: float = 120.0) -> dict[str, Any]:
    info = _read_info()
    if not info:
        raise HelperError("HELPER_NOT_RUNNING", "输入小助手未运行，请先调用 mw_input_helper(op='start')")
    return _rpc(int(info["port"]), str(info["token"]), {"op": "sequence", "steps": steps, "hwnd": hwnd}, timeout=timeout)


def helper_focus(hwnd: int | None = None, timeout: float = 15.0) -> dict[str, Any]:
    info = _read_info()
    if not info:
        raise HelperError("HELPER_NOT_RUNNING", "输入小助手未运行")
    return _rpc(int(info["port"]), str(info["token"]), {"op": "focus_game", "hwnd": hwnd}, timeout=timeout)


def ensure_helper(allow_uac: bool = True, uac_timeout: float = 90.0, idle_timeout: float = 14400.0) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (status, meta). If MCP itself is admin, caller can run locally; otherwise launch elevated helper via UAC once."""
    st = helper_status()
    if st.get("running") and st.get("is_admin"):
        return st, {"reused": True, "uac_prompted": False}
    if not allow_uac:
        bat = generate_manual_launcher_bat()
        raise HelperError(
            "HELPER_UAC_REQUIRED",
            "游戏以管理员权限运行，屏幕坐标点击需要提权输入小助手。两种开启方式："
            f"① 设 allow_uac=True 尝试自动拉起（弹出 UAC 点「是」）；② 若被安全中心拦截，请用户手动右键以管理员身份运行 {bat} 后再调用。",
        )
    bat = generate_manual_launcher_bat()
    launch_id = uuid.uuid4().hex
    py_exe = sys_executable()  # 仅使用 python.exe，不使用 pythonw.exe
    params = f'-m minworld_mcp.input_helper --launch-id {launch_id} --idle-timeout {float(idle_timeout):.0f}'
    try:
        hinst = win32api.ShellExecute(0, "runas", py_exe, params, str(REPO_ROOT), win32con.SW_SHOWNORMAL)
        if int(hinst) <= 32:
            raise HelperError("HELPER_SPAWN_FAILED", f"ShellExecute(runas) 返回码 {hinst}")
    except pywintypes.error as e:
        err_code = getattr(e, "winerror", None) or (e.args[0] if e.args and isinstance(e.args[0], int) else 0)
        if err_code == 1223:
            raise HelperError("UAC_CANCELLED", f"用户取消了 UAC 授权弹窗。也可手动右键以管理员身份运行 {bat}（纯批处理脚本）。") from e
        if err_code == 5:
            raise HelperError(
                "HELPER_SPAWN_BLOCKED",
                f"系统安全策略拦截了由 AI 工具链代拉管理员进程（拒绝访问，符合安全边界，未做绕过）。"
                f"请用户自己在资源管理器中【右键 -> 以管理员身份运行】此文件：{bat}，运行后回到对话告诉 AI 重试即可自动连接。",
            ) from e
        raise HelperError("UAC_LAUNCH_FAILED", f"拉起管理员输入小助手失败（winerror={err_code}）: {e}。手动方案：右键以管理员身份运行 {bat}") from e

    deadline = time.monotonic() + max(5.0, float(uac_timeout))
    last_reason = "waiting_for_info"
    while time.monotonic() < deadline:
        info = _read_info()
        if info and info.get("launch_id") == launch_id:
            try:
                pong = _rpc(int(info["port"]), str(info["token"]), {"op": "ping"}, timeout=2.0)
                if pong.get("is_admin"):
                    return {"running": True, "pid": pong["pid"], "port": info["port"], "is_admin": True}, {"reused": False, "uac_prompted": True}
                last_reason = "helper_not_admin"
            except Exception as e:
                last_reason = str(e)
        else:
            # Also check if consent.exe UAC window is currently visible for better UX hint
            last_reason = "waiting_for_user_uac_consent"
        time.sleep(0.5)
    raise HelperError(
        "UAC_TIMEOUT",
        f"在 {uac_timeout:.0f} 秒内未完成输入小助手启动（最后状态: {last_reason}）。如果屏幕上还有「用户账户控制」弹窗，请点击「是」后重试。",
    )


def stop_helper(timeout: float = 5.0) -> dict[str, Any]:
    st = helper_status()
    if not st.get("running"):
        try:
            if HELPER_INFO_PATH.exists():
                HELPER_INFO_PATH.unlink()
        except Exception:
            pass
        return {"stopped": True, "was_running": False}
    info = _read_info() or {}
    _rpc(int(info["port"]), str(info["token"]), {"op": "shutdown"}, timeout=timeout)
    for _ in range(20):
        time.sleep(0.2)
        if not helper_status().get("running"):
            break
    return {"stopped": not helper_status().get("running"), "was_running": True}


def manual_launcher_bat_path() -> Path:
    return REPO_ROOT / "tools" / "start_input_helper_admin.bat"


def generate_manual_launcher_bat() -> str:
    """Generate a pure-ASCII batch script so the user can right-click -> Run as administrator outside AI sandbox.

    Never launched programmatically by MCP to bypass sandbox rules; purely for explicit user action.
    """
    p = manual_launcher_bat_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    py = sys_executable().replace("/", "\\")
    cwd = str(REPO_ROOT)
    lines = [
        "@echo off",
        "setlocal",
        "REM MiniWorld MCP input helper - double-click to self-elevate via UAC, or right-click Run as administrator.",
        "REM Only for explicit user execution; never launched by the MCP server itself.",
        "net session >nul 2>&1",
        "if errorlevel 1 (",
        "  echo [MiniWorld MCP] Requesting administrator privileges via UAC...",
        "  powershell -NoProfile -ExecutionPolicy Bypass -Command \"Start-Process -FilePath '%~f0' -Verb RunAs\"",
        "  exit /b 0",
        ")",
        "cd /d \"" + cwd + "\"",
        "echo [MiniWorld MCP] Starting whitelist input helper (127.0.0.1 only, closes on window close or Ctrl+C)...",
        f"\"{py}\" -m minworld_mcp.input_helper --idle-timeout 14400 --max-seconds 28800",
        "pause",
    ]
    p.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    return str(p)


def sys_executable() -> str:
    import sys
    return sys.executable


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="MiniWorld MCP elevated whitelist input helper")
    ap.add_argument("--launch-id", default="")
    ap.add_argument("--idle-timeout", type=float, default=14400.0)
    ap.add_argument("--max-seconds", type=float, default=28800.0)
    args = ap.parse_args()
    log_dir = RUNTIME_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        serve_helper(idle_timeout=args.idle_timeout, max_seconds=args.max_seconds, launch_id=args.launch_id)
    except Exception as e:
        with (log_dir / "input_helper_error.log").open("a", encoding="utf-8") as f:
            f.write(f"{time.time()} {type(e).__name__}: {e}\n")
        raise


if __name__ == "__main__":
    main()
