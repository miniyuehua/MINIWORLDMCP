"""Client for the injected native bridge (bundled minworld_mcp/native/mw_bridge.dll, 127.0.0.1:7801).

Flow:
1. native_helper.py (elevated, started once per session via tools/start_native_bridge_admin.bat)
   injects the bundled mw_bridge.dll into MiniGameApp.exe.
2. The DLL listens on 127.0.0.1:<port> with a random token and exposes (all JSON, token gated):
     GET  /health  /state  /modules  /capabilities
     GET  /logs?since=&limit=&level=&event=      queryable in-memory operation log ring
     GET  /stream?since=&wait_ms=&limit=&types=&level=  long-poll event stream (state changes included)
     GET  /watch  / POST /watch  / POST /unwatch state probes (subscribe to Lua state snapshots)
     POST /wait    {"code": "return cond", "timeout_ms": 8000}  block until Lua condition is truthy
     GET  /api?path=&prefix=&depth=&limit=       reflect Lua globals/tables (API discovery)
     POST /lua     {"code": "...", "session": "repl", "timeout_ms": 5000, "detail": "full"}
     POST /batch   {"items": [{"code": "..."}, ...]}
     POST /session/reset {"session": "..."} | {"all": true}
     POST /log     {"level": "info", "event": "note", "msg": "..."}
     GET/POST /config   runtime feature switches (toggle endpoint groups, persisted to sidecar)
3. Lua runs on the game's UI thread (WndProc subclass + WM_APP message jobs), using the game's
   own LuaJIT state captured by IAT hooks on lua51.dll imports. A count hook enforces a wall-clock
   deadline, and named sessions are isolated registry-backed environments (never written into _G).

Developer / edit-mode only; no anti-cheat evasion is attempted and the port never binds
anything other than loopback.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR, ensure_runtime_dirs, portable_state_dir

BRIDGE_CONFIG_PATH = RUNTIME_DIR / "native_bridge.json"
HELPER_INFO_PATH = RUNTIME_DIR / "native_helper.json"

# Auto-injection: when the bridge port is unreachable (game restarted / never injected) and the
# elevated helper is alive, inject automatically. Failed attempts are throttled so hot paths
# (every lua_run / gameplay op) never pay more than one fast health probe.
AUTO_FAIL_COOLDOWN = 20.0      # seconds before retrying after an inject failure (e.g. game not running)
AUTO_HELPER_BACKOFF = 45.0     # seconds before re-probing when the helper itself is offline
AUTO_STATE_WAIT = 1.5          # seconds to wait for lua_State capture when the port is already up

_AUTO_LOCK = threading.Lock()
_AUTO_STATE: dict[str, Any] = {
    "last_attempt": 0.0, "cooldown": 0.0, "last_ok": False, "last_reason": "",
    "last_error": "", "attempts": 0, "injected": 0, "watcher": False,
}
_WATCH_STARTED = False


class NativeBridgeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def launcher_hint() -> str:
    """Portable launcher path shown to the user (generated .bat with exact interpreter and runtime dir)."""
    try:
        from .launchers import resolve_launcher_bat
        return str(resolve_launcher_bat("native_helper"))
    except Exception:
        return "tools/start_native_bridge_admin.bat"


_STATE_OK_CACHE: dict[str, Any] = {"cfg": None}


def _portable_bridge_config_path() -> Path:
    return portable_state_dir() / "native_bridge.json"


def _portable_helper_info_path() -> Path:
    return portable_state_dir() / "native_helper.json"


def _bridge_configs() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    # An explicit MW_RUNTIME_DIR expresses strict isolation (tests / sandboxes): never fall
    # back to the shared per-user bridge config and accidentally drive a real game.
    paths = [BRIDGE_CONFIG_PATH]
    if not os.environ.get("MW_RUNTIME_DIR"):
        paths.append(_portable_bridge_config_path())
    for path in paths:
        try:
            if path.exists():
                d = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(d, dict) and d.get("port"):
                    key = (d.get("port"), str(d.get("token", "")))
                    if key not in seen:
                        seen.add(key)
                        out.append(d)
        except Exception:
            pass
    last = _STATE_OK_CACHE.get("cfg")
    if last is not None:
        out.sort(key=lambda c: 0 if (c.get("port"), str(c.get("token", ""))) == last else 1)
    return out


def _bridge_config() -> dict[str, Any]:
    cfgs = _bridge_configs()
    return cfgs[0] if cfgs else {}


def _helper_info() -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    paths = [HELPER_INFO_PATH] if os.environ.get("MW_RUNTIME_DIR") else [HELPER_INFO_PATH, _portable_helper_info_path()]
    for path in paths:
        try:
            if path.exists():
                d = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(d, dict) and d.get("port"):
                    candidates.append(d)
        except Exception:
            pass
    if not candidates:
        return None
    for c in candidates:
        try:
            if _pid_alive(int(c.get("pid", 0))):
                return c
        except Exception:
            continue
    return candidates[0]


def _pid_alive(pid: int) -> bool:
    import ctypes
    import ctypes.wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    ctypes.set_last_error(0)
    h = k32.OpenProcess(0x1000, False, int(pid))
    if h:
        k32.CloseHandle(h)
        return True
    return ctypes.get_last_error() == 5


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


def _http(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 8.0,
          params: dict[str, Any] | None = None) -> dict[str, Any]:
    cfgs = _bridge_configs()
    if not cfgs:
        raise NativeBridgeError("NO_BRIDGE_CONFIG", "未找到 native_bridge.json（尚未注入过或助手未启动）")
    last_exc: NativeBridgeError | None = None
    for idx, cfg in enumerate(cfgs):
        try:
            res = _http_with_cfg(cfg, method, path, body=body, timeout=timeout, params=params)
            _STATE_OK_CACHE["cfg"] = (cfg.get("port"), str(cfg.get("token", "")))
            return res
        except NativeBridgeError as e:
            last_exc = e
            if e.code != "BRIDGE_UNREACHABLE" and not str(e).startswith("HTTP 401") and not str(e).startswith("HTTP 403"):
                raise
            if idx + 1 < len(cfgs):
                continue
            raise
    raise last_exc or NativeBridgeError("BRIDGE_UNREACHABLE", "原生桥不可达")


def _http_with_cfg(cfg: dict[str, Any], method: str, path: str, body: dict[str, Any] | None = None,
                   timeout: float = 8.0, params: dict[str, Any] | None = None) -> dict[str, Any]:
    port = int(cfg["port"])
    token = str(cfg.get("token", ""))
    url = f"http://127.0.0.1:{port}{path}"
    if params:
        clean = {k: v for k, v in params.items() if v is not None and v != ""}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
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
        if e.code in (401, 403):
            raise NativeBridgeError("BRIDGE_HTTP_ERROR", f"HTTP {e.code}: {raw[:200]}")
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


def capabilities(timeout: float = 3.0) -> dict[str, Any]:
    """Bridge self-description: version, features, endpoints, limits."""
    return _http("GET", "/capabilities", timeout=timeout)


def modules(timeout: float = 4.0) -> dict[str, Any]:
    return _http("GET", "/modules", timeout=timeout)


def rtti(name: str = "", module: str = "", timeout: float = 20.0) -> dict[str, Any]:
    """RTTI class index of the engine module (bridge v2.5+).

    name="" -> summary (class/vtable counts, module path, build time).
    name="ScriptBridge" -> that class's vtable RVAs + function slot counts
    (version-independent: located via vtable[-1]->COL->TypeDescriptor, legacy
    "V" obfuscation prefix stripped automatically on match).
    """
    params: dict[str, Any] = {}
    if name:
        params["name"] = name
    if module:
        params["module"] = module
    try:
        res = _http("GET", "/rtti", timeout=timeout, params=params)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def objects(name: str, read_bytes: int = 64, max_results: int = 20, scan_mb: int = 4096,
            timeout: float = 90.0) -> dict[str, Any]:
    """Heap scan for live instances of an RTTI-known class (bridge v2.6+).

    Finds objects by vtable-pointer match (qword == runtime module base + vtable RVA)
    across committed readable memory. Read-only and SEH-guarded. Returns instance
    addresses with an optional hex preview of the object header (read_bytes, max 512).
    """
    params: dict[str, Any] = {"name": name, "read": int(read_bytes), "max": int(max_results),
                              "scan_mb": int(scan_mb)}
    try:
        res = _http("GET", "/objects", timeout=timeout, params=params)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def probe(addr: str, read: int = 64, timeout: float = 10.0) -> dict[str, Any]:
    """Arbitrary read-only memory read at a hex address (bridge v2.7+).

    Crash-safe via ReadProcessMemory(self): unmapped/freed pages return a
    structured ``read_failed`` error. Returns ``hex`` plus the first qwords
    (``qwords``) for pointer inspection; when the address is inside the game
    module, ``module_rva`` maps it back to the file image for offline
    cross-reference (sdk_verify / vtable_disasm).
    """
    params: dict[str, Any] = {"addr": addr, "read": int(read)}
    try:
        res = _http("GET", "/probe", timeout=timeout, params=params)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def _norm_arg(v: Any) -> str:
    """Bridge parses arg* as hex; serialize Python ints as 0x.. so decimal callers work."""
    n = int(v)
    return f"0x{n:x}" if n >= 0 else f"-0x{-n:x}"


def _norm_coord(coord: Any) -> str:
    """Normalize coord param: None/'' -> '', 'x,y,z' -> itself, (x,y,z) -> 'x,y,z'."""
    if coord is None or coord == "":
        return ""
    if isinstance(coord, (tuple, list)):
        if len(coord) != 3:
            raise ValueError("coord tuple must have exactly 3 elements")
        return ",".join(str(int(v)) for v in coord)
    return str(coord)


def callv_slot(obj: str, name: str, slot: int, arg1: int = 0, arg2: int = 0, arg3: int = 0,
               arg4: int = 0, arg5: int = 0, coord: Any = "", timeout: float = 10.0) -> dict[str, Any]:
    """Slot-based direct call (bridge v2.7.2+, preferred form of callv).

    Resolves the function address from the live vtable memory of the RTTI-validated
    class ``name`` (slot N) and verifies obj->vtable belongs to that class before
    calling — no hand-derived function addresses (a wrong one crashed the game).
    arg4/arg5 are passed as stack params (bridge v2.7.3+). coord='X,Y,Z' (or a
    3-tuple) constructs a stack WCoord in the bridge and replaces arg1 with its
    pointer (bridge v2.7.4+) — used by World slot 85 block write.
    """
    params: dict[str, Any] = {"obj": obj, "name": name, "slot": int(slot),
                              "arg1": _norm_arg(arg1), "arg2": _norm_arg(arg2), "arg3": _norm_arg(arg3),
                              "arg4": _norm_arg(arg4), "arg5": _norm_arg(arg5)}
    c = _norm_coord(coord)
    if c:
        params["coord"] = c
    try:
        res = _http("GET", "/callv", timeout=timeout, params=params)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def callv(obj: str, func: str, arg1: int = 0, arg2: int = 0, arg3: int = 0,
          arg4: int = 0, arg5: int = 0, coord: Any = "", timeout: float = 10.0) -> dict[str, Any]:
    """Direct native method call (bridge v2.7.1+, the L1 payoff endpoint).

    Calls func(obj, arg1..arg5) with the MS x64 convention (rcx=obj; arg4/arg5
    passed on the stack, bridge v2.7.3+) and returns rax plus elapsed_us.
    Guards: func must be inside the game module image; obj is RPM-validated
    readable. Slot semantics must be vetted offline (tools/vtable_disasm.py)
    before calling — start with proven pure getters, e.g. MainWorldProxy slot 25
    (``mov rax,[rcx+8]; ret``, returns inner object).
    """
    params: dict[str, Any] = {"obj": obj, "func": func, "arg1": _norm_arg(arg1),
                              "arg2": _norm_arg(arg2), "arg3": _norm_arg(arg3),
                              "arg4": _norm_arg(arg4), "arg5": _norm_arg(arg5)}
    c = _norm_coord(coord)
    if c:
        params["coord"] = c
    try:
        res = _http("GET", "/callv", timeout=timeout, params=params)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def slot_policy(timeout: float = 4.0) -> dict[str, Any]:
    """Query the bridge's function admission guard (v2.7.6+): vetted slots + blacklisted RVAs."""
    return _http("GET", "/slot_policy", timeout=timeout)


def block_write(obj: str, name: str = "World", slot: int = 85, items: Any = None,
                src: int = 3, timeout: float = 30.0) -> dict[str, Any]:
    """Batched native block write via a single HTTP round trip (bridge v2.7.5+).

    items: list of dicts {x,y,z,blockid,state} or compact 5-element arrays
           [x,y,z,blockid,state]. Bridge resolves the function from the live
           vtable with RTTI instance-of guard and loops the pure-engine slot.
    """
    body = {"obj": obj, "name": name, "slot": int(slot), "src": int(src), "items": items or []}
    try:
        res = _http("POST", "/block_write", body=body, timeout=timeout)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def logs(since: int = 0, limit: int = 100, level: str = "", event: str = "", timeout: float = 4.0) -> dict[str, Any]:
    """Query the bridge's in-memory operation log ring (seq cursor based, newest last)."""
    return _http("GET", "/logs", timeout=timeout,
                 params={"since": int(since), "limit": int(limit), "level": level, "event": event})


def api(path: str = "_G", prefix: str = "", depth: int = 1, limit: int = 200, timeout: float = 6.0) -> dict[str, Any]:
    """Reflect Lua globals/tables: dotted path -> list of {path, type} (sorted)."""
    return _http("GET", "/api", timeout=timeout,
                 params={"path": path, "prefix": prefix, "depth": int(depth), "limit": int(limit)})


def lua(code: str, timeout_ms: int = 5000, session: str | None = None,
        detail: str | None = None, http_timeout: float | None = None) -> dict[str, Any]:
    """Evaluate Lua in the game's own LuaJIT state; returns {"ok":..., "count":..., "results":[...]}.

    session: optional named environment (isolated table with __index=_G, kept in the Lua registry).
    detail: "full" adds elapsed_ms/timeout_ms/hook/lua_mem_kb (+session, error_line) to the response;
            compact (default) adds elapsed_ms only.
    http_timeout: optional explicit HTTP socket timeout (seconds). Default keeps legacy behavior.
            Pass a tight value (e.g. 2.5 for timeout_ms=800) for fast UI-thread stall probes.
    """
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "stage": "request", "error": "code 不能为空"}
    body: dict[str, Any] = {"code": code, "timeout_ms": int(timeout_ms)}
    if session:
        body["session"] = session
    if detail:
        body["detail"] = str(detail)
    ht = float(http_timeout) if http_timeout is not None else max(3.0, timeout_ms / 1000.0 + 3.0)
    try:
        res = _http("POST", "/lua", body, timeout=ht)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def batch(items: list[Any], session: str = "", timeout_ms: int = 5000) -> dict[str, Any]:
    """Run many snippets in one round trip. items: list of code strings or {code,label,session,timeout_ms} dicts."""
    norm: list[dict[str, Any]] = []
    for it in items:
        if isinstance(it, str):
            norm.append({"code": it})
        elif isinstance(it, dict):
            norm.append(it)
    body: dict[str, Any] = {"items": norm, "timeout_ms": int(timeout_ms)}
    if session:
        body["session"] = session
    try:
        res = _http("POST", "/batch", body, timeout=max(5.0, timeout_ms / 1000.0 * max(1, len(norm)) + 3.0))
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def reset_session(session: str = "", all_sessions: bool = False) -> dict[str, Any]:
    """Drop one session environment or all of them."""
    body: dict[str, Any] = {"all": True} if all_sessions else {"session": session}
    return _http("POST", "/session/reset", body, timeout=5.0)


# ---------------------------------------------------------------------------- feature switches (v2.4)
KNOWN_FEATURES = ("lua", "batch", "wait", "watch", "stream", "logs", "api", "modules", "session", "config", "rtti", "objects", "probe", "callv", "block_write", "callv_unvetted")


def bridge_config(timeout: float = 4.0) -> dict[str, Any]:
    """Read the bridge's runtime feature map (which endpoint groups are enabled) plus persist path."""
    return _http("GET", "/config", timeout=timeout)


def bridge_config_set(features: dict[str, bool], persist: bool = True, timeout: float = 5.0) -> dict[str, Any]:
    """Toggle endpoint groups at runtime.

    features: {"lua": False, ...} (subset of KNOWN_FEATURES; /health /state /capabilities are
    always on). persist=True writes the map to the bridge's sidecar file so it survives
    game/bridge restarts. Returns the updated /config document.
    """
    if not isinstance(features, dict) or not features:
        raise NativeBridgeError("BAD_REQUEST", "features 必须是非空 dict，例如 {\"lua\": False}")
    unknown = [k for k in features if k not in KNOWN_FEATURES]
    if unknown:
        raise NativeBridgeError("BAD_REQUEST", f"未知功能名: {unknown}；可选: {list(KNOWN_FEATURES)}")
    return _http("POST", "/config", {"features": {str(k): bool(v) for k, v in features.items()},
                                     "persist": bool(persist)}, timeout=timeout)


def log_event(msg: str, level: str = "info", event: str = "note", detail: str = "") -> dict[str, Any]:
    """Append an agent-written entry to the bridge log ring (queryable via mw_native_logs)."""
    return _http("POST", "/log", {"level": level, "event": event, "msg": str(msg), "detail": str(detail)}, timeout=4.0)


def clear_logs() -> dict[str, Any]:
    """Clear the bridge's in-memory operation log ring (seq restarts at 1)."""
    return _http("POST", "/logs/clear", {}, timeout=4.0)


# ---------------------------------------------------------------------------- state stream (v2.1)
def stream(since: int = 0, wait_ms: int = 0, limit: int = 100, types: str = "", level: str = "",
           timeout: float | None = None) -> dict[str, Any]:
    """Long-poll the bridge event stream (state-probe changes included).

    Returns events with seq > since. With wait_ms > 0 the request blocks until a matching event
    arrives (fields: wait_ms &le; 30000) or the wait expires. ``next`` is the cursor for the next call;
    ``types`` is a comma separated event filter (e.g. "state,note"); ``level`` = warn|error.
    """
    w = max(0, min(int(wait_ms), 30000))
    if timeout is None:
        timeout = max(4.0, w / 1000.0 + 4.0)
    return _http("GET", "/stream", timeout=timeout,
                 params={"since": int(since), "wait_ms": w, "limit": int(limit), "types": types, "level": level})


def watch_list(timeout: float = 4.0) -> dict[str, Any]:
    """List registered state probes with their current snapshot (data), counters and last_seq."""
    return _http("GET", "/watch", timeout=timeout)


def watch_add(name: str, code: str, interval_ms: int = 500, timeout_ms: int = 300, timeout: float = 6.0) -> dict[str, Any]:
    """Register (or replace) a named state probe; every snapshot change emits a `state` event."""
    return _http("POST", "/watch", {"name": str(name), "code": str(code), "interval_ms": int(interval_ms),
                                    "timeout_ms": int(timeout_ms)}, timeout=timeout)


def watch_remove(name: str = "", all_watches: bool = False, timeout: float = 4.0) -> dict[str, Any]:
    """Remove one state probe by name, or every probe with all_watches=True."""
    body: dict[str, Any] = {"all": True} if all_watches else {"name": str(name)}
    return _http("POST", "/unwatch", body, timeout=timeout)


def wait(code: str, timeout_ms: int = 8000, interval_ms: int = 150, session: str | None = None,
         timeout: float | None = None) -> dict[str, Any]:
    """Block until Lua ``code`` returns a truthy first value (polled on the game UI thread).

    Returns {ok, satisfied:true, waited_ms, attempts, results, ...}; on timeout
    {ok:true, satisfied:false, timeout:true, waited_ms, attempts, last}; if the condition itself
    raises a Lua error that error result is returned immediately.
    """
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "stage": "request", "error": "code 不能为空"}
    tmo = max(100, min(int(timeout_ms), 60000))
    body: dict[str, Any] = {"code": code, "timeout_ms": tmo, "interval_ms": int(interval_ms)}
    if session:
        body["session"] = session
    if timeout is None:
        timeout = tmo / 1000.0 + 5.0
    try:
        res = _http("POST", "/wait", body, timeout=timeout)
    except NativeBridgeError as e:
        return {"ok": False, "stage": "transport", "error": str(e), "code": e.code}
    res["via"] = "native_bridge"
    return res


def auto_status() -> dict[str, Any]:
    """Snapshot of the automatic injection state (for diagnostics / mw_native_status)."""
    with _AUTO_LOCK:
        st = dict(_AUTO_STATE)
    st["enabled"] = auto_enabled()
    return st


def auto_enabled() -> bool:
    return str(os.environ.get("MW_AUTO_INJECT", "1")).strip().lower() not in ("0", "false", "no", "off")


def auto_inject(reason: str = "", force: bool = False, wait_s: float = 7.0,
                trigger_state: bool = False) -> dict[str, Any]:
    """Ensure the bridge is online without a manual mw_native_inject call.

    Fast path: one /health probe. When the port is already up but lua_State was not captured yet,
    waits briefly (the bridge's own IAT hooks capture it as the game calls Lua every frame).
    Otherwise, if the elevated helper is running, injects the bundled DLL and waits for the port.
    Failed attempts are throttled (``AUTO_FAIL_COOLDOWN`` / ``AUTO_HELPER_BACKOFF``) so hot paths
    stay cheap; pass ``force=True`` to bypass the throttle. Never uses 7800.
    """
    h = health(timeout=1.0)
    if h.get("reachable"):
        if not h.get("lua_state"):
            deadline = time.time() + AUTO_STATE_WAIT
            while time.time() < deadline:
                time.sleep(0.2)
                h = health(timeout=0.8)
                if h.get("lua_state") or not h.get("reachable"):
                    break
        return {"ok": True, "already": True, "lua_state": bool(h.get("lua_state")),
                "pid": h.get("pid"), "port": h.get("port"), "reason": reason or "bridge_online"}
    if not force and not auto_enabled():
        return {"ok": False, "skipped": "disabled", "reason": reason}

    with _AUTO_LOCK:
        now = time.time()
        last = float(_AUTO_STATE.get("last_attempt") or 0.0)
        if not force and last and now - last < float(_AUTO_STATE.get("cooldown") or 0.0):
            return {"ok": False, "skipped": "cooldown",
                    "error": _AUTO_STATE.get("last_error") or "auto inject throttled",
                    "retry_in_s": round(float(_AUTO_STATE.get("cooldown") or 0.0) - (now - last), 1)}
        # Another caller may have injected between the health probe and taking the lock.
        h = health(timeout=1.0)
        if h.get("reachable"):
            return {"ok": True, "already": True, "lua_state": bool(h.get("lua_state")),
                    "pid": h.get("pid"), "port": h.get("port"), "reason": reason}
        helper = helper_status()
        if not helper.get("running"):
            _AUTO_STATE.update(last_attempt=now, cooldown=AUTO_HELPER_BACKOFF, last_ok=False,
                               last_reason=reason, last_error="helper_not_running",
                               attempts=int(_AUTO_STATE.get("attempts") or 0) + 1)
            return {"ok": False, "skipped": "helper_not_running", "reason": reason,
                    "hint": f"运行 {launcher_hint()}（一次 UAC）后会自动注入，无需手动调用 mw_native_inject"}
        res = ensure_injected(trigger_state=trigger_state, wait_s=wait_s)
        ok = bool(res.get("ok"))
        err = ""
        if not ok:
            e = res.get("error") or {}
            err = e.get("message") if isinstance(e, dict) else str(e)
        _AUTO_STATE.update(
            last_attempt=now,
            cooldown=0.0 if ok else AUTO_FAIL_COOLDOWN,
            last_ok=ok,
            last_reason=reason,
            last_error=err,
            attempts=int(_AUTO_STATE.get("attempts") or 0) + 1,
            injected=int(_AUTO_STATE.get("injected") or 0) + (1 if ok and res.get("injected_now") else 0),
        )
        out: dict[str, Any] = {"ok": ok, "already": False, "injected_now": bool(res.get("injected_now")),
                               "lua_state": bool(res.get("lua_state")), "reason": reason,
                               "pid": res.get("pid"), "port": res.get("port")}
        if err:
            out["error"] = err
        return out


def start_auto_watch(interval: float = 8.0) -> bool:
    """Start the background watcher that keeps the bridge injected across game restarts.

    Idempotent; disabled with ``MW_AUTO_INJECT=0``; interval overridable via ``MW_AUTO_INJECT_INTERVAL``.
    """
    global _WATCH_STARTED
    if not auto_enabled():
        return False
    if _WATCH_STARTED:
        return True
    try:
        interval = float(os.environ.get("MW_AUTO_INJECT_INTERVAL") or interval)
    except (TypeError, ValueError):
        interval = 8.0
    interval = max(2.0, interval)

    def _loop() -> None:
        while True:
            try:
                if not health(timeout=0.8).get("reachable"):
                    auto_inject(reason="watch")
            except Exception:  # noqa: BLE001
                pass
            time.sleep(interval)

    th = threading.Thread(target=_loop, name="mw-auto-inject", daemon=True)
    th.start()
    _AUTO_STATE["watcher"] = True
    _WATCH_STARTED = True
    return True


def status() -> dict[str, Any]:
    helper = helper_status()
    bridge = health()
    caps: dict[str, Any] = {}
    if bridge.get("reachable"):
        try:
            caps = capabilities(timeout=1.5)
        except Exception:  # noqa: BLE001
            caps = {}
    out = {
        "ok": True,
        "helper": helper,
        "bridge": bridge,
        "auto": auto_status(),
        "capabilities": {k: caps.get(k) for k in ("version", "protocol", "features", "limits") if k in caps} if caps else {},
        "bridge_config": {"path": str(BRIDGE_CONFIG_PATH), "exists": BRIDGE_CONFIG_PATH.exists(),
                          "port": _bridge_config().get("port")},
        "ready": bool(bridge.get("reachable")),
    }
    if bridge.get("reachable"):
        try:
            cfg = bridge_config(timeout=1.5)
            if cfg.get("ok"):
                out["runtime_features"] = cfg.get("features")
                out["features_persist_file"] = cfg.get("persist_file")
        except Exception:  # noqa: BLE001
            pass  # older DLL without /config
    if bridge.get("reachable") and not caps:
        out["note"] = ("桥在线但未响应 /capabilities：游戏进程里加载的是旧版 DLL。"
                       "重启游戏后（后台自动注入或 mw_native_inject）即可用上当前版本。")
    return out


def ensure_injected(pid: int | None = None, trigger_state: bool = True, wait_s: float = 8.0) -> dict[str, Any]:
    """Make sure the native bridge DLL is injected and the Lua state is captured.

    The bridge captures lua_State* itself through IAT hooks (and retries in the background while
    the game keeps running), so 7800 is only used as an optional last-resort trigger.
    """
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

    # Wait for the bridge's own IAT hooks to capture lua_State (game calls lua every frame).
    state_captured = bool(cur.get("lua_state"))
    triggered = False
    if not state_captured:
        deadline = time.time() + wait_s
        while time.time() < deadline and not state_captured:
            time.sleep(0.3)
            cur = health(timeout=1.5)
            state_captured = bool(cur.get("lua_state"))
    if not state_captured and trigger_state:
        # Optional last resort: poke the game's script runner via 7800 (private port, may be absent).
        try:
            from . import official_bridge
            official_bridge.lua_run("local _mw_state_probe = 1", validate=False)
            triggered = True
        except Exception:
            triggered = False
        deadline = time.time() + wait_s
        while time.time() < deadline and not state_captured:
            time.sleep(0.3)
            cur = health(timeout=1.5)
            state_captured = bool(cur.get("lua_state"))
    return {
        "ok": True,
        "injected_now": injected_now,
        "triggered_state_probe": triggered,
        "lua_state": state_captured,
        "pid": cur.get("pid"),
        "port": cur.get("port"),
        "health": cur,
    }


def try_lua(code: str, timeout_ms: int = 5000, detail: str | None = None) -> dict[str, Any] | None:
    """For mw_lua_run: use the native bridge when it is up (auto-injecting if the helper is alive),
    else return None so the caller falls back to the 7800 submit path."""
    h = health(timeout=1.0)
    if not h.get("reachable"):
        auto = auto_inject(reason="mw_lua_run")
        if not auto.get("ok"):
            return None
    res = lua(code, timeout_ms=timeout_ms, detail=detail)
    if res.get("stage") in ("transport", "state"):
        # Lost the bridge or the Lua state between the probe and the call -> caller falls back.
        return None
    res["via"] = "native_bridge"
    return res


def reset_auto_state() -> None:
    """Reset the auto-injection throttle/statistics (tests / manual recovery)."""
    with _AUTO_LOCK:
        _AUTO_STATE.update(last_attempt=0.0, cooldown=0.0, last_ok=False, last_reason="",
                           last_error="", attempts=0, injected=0)
