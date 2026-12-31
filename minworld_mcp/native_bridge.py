"""Client for the injected native bridge (bundled minworld_mcp/native/mw_bridge.dll, 127.0.0.1:7801).

Flow:
1. native_helper.py (elevated, started once per session via tools/start_native_bridge_admin.bat)
   injects the bundled mw_bridge.dll into MiniGameApp.exe.
2. The DLL listens on 127.0.0.1:<port> with a random token and exposes:
     GET  /health   GET /modules   GET /state
     POST /lua      {"code": "return 1+1"}  -> {"ok": true, "count": 1, "results": [2]}
3. Lua runs on the game's UI thread (WndProc subclass + WM_APP message), using the game's
   own LuaJIT state captured by IAT hooks on lua51.dll imports.

Developer / edit-mode only; no anti-cheat evasion is attempted and the port never binds
anything other than loopback.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any

from .config import RUNTIME_DIR, ensure_runtime_dirs

BRIDGE_CONFIG_PATH = RUNTIME_DIR / "native_bridge.json"
HELPER_INFO_PATH = RUNTIME_DIR / "native_helper.json"


class NativeBridgeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def launcher_hint() -> str:
    """Portable launcher path shown to the user (repo tools/ copy, else generated under runtime/tools)."""
    try:
        from .launchers import resolve_launcher_bat
        return str(resolve_launcher_bat("native_helper"))
    except Exception:
        return "tools/start_native_bridge_admin.bat"


def _bridge_config() -> dict[str, Any]:
    try:
        if BRIDGE_CONFIG_PATH.exists():
            return json.loads(BRIDGE_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _helper_info() -> dict[str, Any] | None:
    try:
        if HELPER_INFO_PATH.exists():
            return json.loads(HELPER_INFO_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def _pid_alive(pid: int) -> bool:
    import ctypes
    import ctypes.wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    h = k32.OpenProcess(0x1000, False, int(pid))
    if h:
        k32.CloseHandle(h)
        return True
    return False


def helper_rpc(req: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
    info = _helper_info()
    if not info or not _pid_alive(int(info.get("pid", 0))):
        raise NativeBridgeError("HELPER_NOT_RUNNING", f"原生注入助手未运行，请先运行 {launcher_hint()}（一次 UAC）")
    payload = json.dumps({**req, "token": str(info.get("token", ""))}, ensure_ascii=False).encode("utf-8") + b"\n"
    with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(payload)
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < 4_000_000:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    if not buf:
        raise NativeBridgeError("HELPER_NO_RESPONSE", "注入助手未响应")
    resp = json.loads(buf.decode("utf-8"))
    if not resp.get("ok"):
        err = resp.get("error") or {}
        raise NativeBridgeError(str(err.get("code", "HELPER_EXEC_FAILED")), str(err.get("message", "注入助手执行失败")))
    return resp.get("result") or {}


def helper_status() -> dict[str, Any]:
    info = _helper_info()
    if not info:
        return {"running": False, "reason": "no_info_file"}
    if not _pid_alive(int(info.get("pid", 0))):
        return {"running": False, "reason": "process_exited", "pid": info.get("pid")}
    try:
        pong = helper_rpc({"op": "ping"}, timeout=2.0)
        return {"running": True, "pid": pong.get("pid", info.get("pid")), "port": info.get("port"),
                "is_admin": pong.get("is_admin"), "v": pong.get("v")}
    except Exception as e:  # noqa: BLE001
        return {"running": False, "reason": f"ping_failed: {e}", "pid": info.get("pid")}


def game_modules(pid: int | None = None) -> dict[str, Any]:
    """Diagnostic: list modules loaded in the game process (needs the elevated helper)."""
    return helper_rpc({"op": "modules", **({"pid": int(pid)} if pid else {})}, timeout=20.0)


def reload_helper(timeout: float = 25.0) -> dict[str, Any]:
    """Ask the elevated helper to re-exec itself from updated source (no extra UAC)."""
    return helper_rpc({"op": "reload"}, timeout=timeout)


def _http(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 8.0) -> dict[str, Any]:
    cfg = _bridge_config()
    if not cfg.get("port"):
        raise NativeBridgeError("NO_BRIDGE_CONFIG", "未找到 runtime/native_bridge.json（尚未注入过或助手未启动）")
    port = int(cfg["port"])
    token = str(cfg.get("token", ""))
    url = f"http://127.0.0.1:{port}{path}"
    data = None
    headers = {"X-MW-Token": token}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            raise NativeBridgeError("BRIDGE_HTTP_ERROR", f"HTTP {e.code}: {raw[:300]}")
    except Exception as e:  # noqa: BLE001
        raise NativeBridgeError("BRIDGE_UNREACHABLE", f"无法连接原生桥 127.0.0.1:{port}: {e}")
    try:
        return json.loads(raw)
    except Exception:
        raise NativeBridgeError("BRIDGE_BAD_JSON", f"原生桥返回非 JSON: {raw[:200]}")


def health(timeout: float = 2.0) -> dict[str, Any]:
    try:
        h = _http("GET", "/health", timeout=timeout)
        if h.get("ok"):
            h["reachable"] = True
            return h
    except Exception as e:  # noqa: BLE001
        return {"reachable": False, "error": str(e)}
    return {"reachable": False, "error": "unexpected health response"}


def modules(timeout: float = 4.0) -> dict[str, Any]:
    return _http("GET", "/modules", timeout=timeout)


def lua(code: str, timeout_ms: int = 5000) -> dict[str, Any]:
    """Evaluate Lua in the game's own LuaJIT state; returns {"ok":..., "count":..., "results":[...]}."""
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "stage": "request", "error": "code 不能为空"}
    try:
        res = _http("POST", "/lua", {"code": code, "timeout_ms": int(timeout_ms)}, timeout=max(3.0, timeout_ms / 1000.0 + 3.0))
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def status() -> dict[str, Any]:
    helper = helper_status()
    bridge = health()
    return {
        "ok": True,
        "helper": helper,
        "bridge": bridge,
        "bridge_config": {"path": str(BRIDGE_CONFIG_PATH), "exists": BRIDGE_CONFIG_PATH.exists(),
                          "port": _bridge_config().get("port")},
        "ready": bool(bridge.get("reachable")),
    }


def ensure_injected(pid: int | None = None, trigger_state: bool = True, wait_s: float = 8.0) -> dict[str, Any]:
    """Make sure the native bridge DLL is injected and the Lua state is captured."""
    cur = health(timeout=1.5)
    injected_now = False
    if not cur.get("reachable"):
        helper = helper_status()
        if not helper.get("running"):
            return {
                "ok": False,
                "error": {"code": "HELPER_NOT_RUNNING",
                          "message": f"原生注入助手未运行：请运行 {launcher_hint()}（一次 UAC 同意）",
                          "outcome": "failed", "retryable": True},
            }
        try:
            inj = helper_rpc({"op": "inject", "pid": pid} if pid else {"op": "inject"}, timeout=30.0)
        except NativeBridgeError as e:
            return {"ok": False, "error": {"code": e.code, "message": str(e), "outcome": "failed", "retryable": False}}
        if not inj.get("loaded"):
            return {"ok": False, "error": {"code": "INJECT_FAILED", "message": f"注入失败: {json.dumps(inj, ensure_ascii=False, default=str)}", "outcome": "failed", "retryable": False}}
        injected_now = True
        deadline = time.time() + wait_s
        while time.time() < deadline:
            time.sleep(0.25)
            cur = health(timeout=1.5)
            if cur.get("reachable"):
                break
    if not cur.get("reachable"):
        return {"ok": False, "error": {"code": "BRIDGE_NOT_REACHABLE",
                                       "message": f"已注入但原生桥端口未就绪: {cur.get('error')}",
                                       "outcome": "unknown", "retryable": True}}

    # Capture the game's lua_State if not yet captured: trigger one script execution via 7800.
    state_captured = bool(cur.get("lua_state"))
    triggered = False
    if not state_captured and trigger_state:
        try:
            from . import official_bridge
            official_bridge.lua_run("local _mw_state_probe = 1", validate=False)
            triggered = True
        except Exception:
            pass
        deadline = time.time() + wait_s
        while time.time() < deadline:
            time.sleep(0.3)
            cur = health(timeout=1.5)
            if cur.get("lua_state"):
                state_captured = True
                break
    return {
        "ok": True,
        "injected_now": injected_now,
        "triggered_state_probe": triggered,
        "lua_state": state_captured,
        "pid": cur.get("pid"),
        "port": cur.get("port"),
        "health": cur,
    }


def try_lua(code: str, timeout_ms: int = 5000) -> dict[str, Any] | None:
    """For mw_lua_run: use the native bridge when it is already up, else return None."""
    h = health(timeout=1.0)
    if not h.get("reachable"):
        return None
    res = lua(code, timeout_ms=timeout_ms)
    res["via"] = "native_bridge"
    return res
