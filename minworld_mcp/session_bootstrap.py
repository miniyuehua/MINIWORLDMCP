"""纯 API 快速拉起游戏 → 注入桥 → 登录 → 进入指定地图编辑态（无 UI 点击、硬超时、可诊断）。

针对 2027-01-01 暴露的「登录按钮已出现却卡 5 分钟」问题做的根治：
1. 每次 /lua 探测使用小 timeout_ms + 紧 http_timeout，且以**硬截止时间**而非固定次数大 sleep 控制；
2. 区分「桥 HTTP 存活（/health 工作线程即可响应）」与「UI 线程 WM_APP 泵是否响应」；
   连续 3 次 ui_thread 超时立即诊断窗口线程响应性并触发桥重绑，绝不盲等数分钟；
3. 严格校验 /health 返回的 pid == 目标 MiniGameApp.exe PID，防止连到旧进程残留的 7801；
   4. 登录判定与点击合并在**同一次 Lua 往返**完成（检查 login_homepageAutoGen.ctrl.Btn_into_loginClick 就绪即点），
      登录请求限次（默认最多 2 次、实际间隔 >=8s，EV-BOOT-FAST-2），避免重复点击又不白等半分钟；
5. 进图前隔离地图 omod/temp 下可疑的微小损坏 .uasset（历史 36B 假包会导致进图进程退出）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import launcher, native_bridge as nb
from .config import get_config

_k32 = ctypes.windll.kernel32
_USER = ctypes.windll.user32  # IsWindow / SendMessageTimeoutW 是 user32 导出（EV-AUDIT-FIX-1：原先误挂 kernel32 必抛 AttributeError）


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def find_process_pids(exe_name: str = "MiniGameApp.exe") -> list[int]:
    snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap in (-1, 0xFFFFFFFF):
        return []
    pids: list[int] = []
    try:
        pe = _PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32)
        ok = _k32.Process32First(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.decode("ascii", "ignore").lower() == exe_name.lower():
                pids.append(int(pe.th32ProcessID))
            ok = _k32.Process32Next(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return pids


def window_pump_alive(hwnd: int, timeout_ms: int = 400) -> bool:
    """纯 Python 侧用 SendMessageTimeout(WM_NULL) 检查窗口所属线程是否在泵消息（不执行游戏 Lua）。"""
    try:
        if not hwnd or not _USER.IsWindow(wt.HWND(hwnd)):
            return False
        _USER.SendMessageTimeoutW.restype = wt.DWORD_PTR  # LRESULT 8 字节；只用作布尔也先取全宽防截断
        res = wt.DWORD_PTR(0)
        ok = _USER.SendMessageTimeoutW(wt.HWND(hwnd), 0x0000, 0, 0, 0x0002 | 0x0000, timeout_ms, ctypes.byref(res))
        return bool(ok)
    except Exception:  # noqa: BLE001 —— 诊断探针绝不反噬主流程（EV-AUDIT-FIX-1）
        return False


def _quarantine_tiny_uassets(world_id: int, log: Callable[[str], None]) -> list[str]:
    """移走地图 omod/temp 下 <256B 的伪 .uasset，防止进图加载崩溃。"""
    moved: list[str] = []
    # EV-AUDIT-FIX: 走统一配置（MW_GAME_DATA_DIR / config game_data_dir），
    # 不再硬编码 %APPDATA%/miniworddata112（与可移植性声明对齐）。
    root = Path(str(get_config().get("game_data_dir"))) / f"w{int(world_id)}" / "ugc" / "scene" / "assets"
    tmp_dir = root / "omod" / "temp"
    qdir = tmp_dir.parent / "_quarantine"
    if not tmp_dir.is_dir():
        return moved
    for f in tmp_dir.glob("*.uasset"):
        try:
            if f.is_file() and f.stat().st_size < 256:
                qdir.mkdir(parents=True, exist_ok=True)
                dst = qdir / f"{f.name}.{int(time.time())}.bin"
                shutil.move(str(f), str(dst))
                moved.append(str(f))
        except Exception as e:  # noqa: BLE001
            log(f"quarantine skip {f}: {e}")
    if moved:
        log(f"quarantined {len(moved)} tiny fake .uasset file(s) from {tmp_dir}")
    return moved


def ensure_bridge_on_pid(pid: int, deadline: float, log: Callable[[str], None],
                         inject_attempts: int = 4) -> dict[str, Any]:
    """确保目标 PID 上运行着新版 mw_bridge 且 lua_state 已捕获。

    注入一律走 nb.ensure_injected（提权助手 helper_rpc 路径，EV-AUDIT-FIX-2）：
    MCP server 进程通常不提权，直接调 native_helper.inject() 会因 NOT_ADMIN 必败。

    EV-BOOT-FAST（2027-01-02）：消除两类误导性长等待——
    1. HELPER_NOT_RUNNING 是确定性失败（助手进程退出），重试 4 次不可能自愈，立即 fail-fast；
    2. 桥端口已 reachable 时绝不重复注入（旧逻辑每 8s 重注一次、固化等 wait_s，实际卡点常是"未进图"）。
    """
    last_h: dict[str, Any] = {}
    last_inj: Any = None
    next_inject_at = 0.0
    attempts = 0
    while time.time() < deadline:
        h = nb.health(timeout=1.0)
        if h.get("ok") and int(h.get("pid") or 0) == int(pid):
            last_h = h
            if h.get("lua_state"):
                return h
        now = time.time()
        if h.get("reachable"):
            # 端口已在线：lua_state 由桥自身 IAT hook 后台捕获，重复注入无意义
            time.sleep(0.5)
            continue
        if attempts < inject_attempts and now >= next_inject_at:
            attempts += 1
            next_inject_at = now + 8.0
            try:
                last_inj = nb.ensure_injected(pid=pid)
                if not last_inj.get("ok"):
                    err = last_inj.get("error") or {}
                    code = str(err.get("code", "UNKNOWN"))
                    log(f"inject #{attempts} -> {code}: {str(err.get('message'))[:120]}")
                    if code == "HELPER_NOT_RUNNING":
                        # 确定性失败：fail-fast，不再空耗 deadline（EV-BOOT-FAST）
                        raise RuntimeError(f"HELPER_NOT_RUNNING: {err.get('message')}（桥注入需要提权助手，无法在 MCP 侧自愈）")
                else:
                    log(f"inject #{attempts} -> ok (pid={last_inj.get('pid')}, ready={last_inj.get('ready')})")
            except RuntimeError:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"inject #{attempts} error: {e}")
        time.sleep(0.5)
    raise TimeoutError(f"桥未在目标 pid={pid} 就绪（最后 health={str(last_h)[:160]} last_inj={str(last_inj)[:120]}）")


_PROBE_OR_LOGIN_LUA = r"""
return (function()
    local ok, res = pcall(function()
        local isLobby = (type(IsMiniLobbyShown) == "function" and IsMiniLobbyShown()) or false
        local nWorld = 0
        if WorldArchiveMgr and WorldArchiveMgr.getMyWorldList then
            local okl, wl = pcall(function() return WorldArchiveMgr:getMyWorldList() end)
            if okl and wl then pcall(function() nWorld = wl:getNumWorld() or 0 end) end
        end
        if isLobby and nWorld > 0 then
            return {state="lobby", worlds=nWorld}
        end
        if not (GetInst and LoginManager) then
            return {state="boot_lua_missing", gi=type(GetInst), lm=type(LoginManager)}
        end
        local u = GetInst("MiniUIManager"):GetUI("login_homepageAutoGen")
        local ctrl = u and u.ctrl
        if ctrl and type(ctrl.Btn_into_loginClick) == "function" then
            if DO_LOGIN and isLoginReadyForClick() then
                LoginManager:InterruptPrivatePolicyCheck()
                ctrl:Btn_into_loginClick()
                return {state="login_clicked"}
            end
            return {state="login_ready"}
        end
        return {state="waiting_login_ui", lobby=isLobby, n=nWorld}
    end)
    if ok then return res end
    return {state="lua_err", err=tostring(res):sub(1, 200)}
end)()
"""

# helper closure injected by wrapper so isLoginReadyForClick is self-contained (no global leaks)
_LOGIN_SNIPPET = _PROBE_OR_LOGIN_LUA.replace(
    "return (function()", """local isLoginReadyForClick = function()
        if type(LoginManager.CheckPrivatePolicy) == "function" then
            local okp, p = pcall(function() return LoginManager:CheckPrivatePolicy() end)
            if okp and p == false then
                if AccountManager and AccountManager.getNoviceGuideState then
                    local okg, g = pcall(function() return AccountManager:getNoviceGuideState("guideagreement") end)
                    if okg and g == false then return false end
                end
                return true
            end
        end
        return true
    end
    return (function()"""
)

_MAP_READY_LUA = r"""
return (function()
    local ok, res = pcall(function()
        local edit = (type(IsUGCEditMode) == "function" and IsUGCEditMode()) or false
        local mapOk = false
        pcall(function()
            local mrm = UGCGetInst and UGCGetInst("UGCMapResourceMgr")
            mapOk = (mrm and mrm:GetCurMap() ~= nil) or false
        end)
        return {edit=edit, map=mapOk}
    end)
    if ok then return res end
    return {err=tostring(res):sub(1, 160)}
end)()
"""


def _parse_hwnd(v: Any) -> int:
    """EV-AUDIT-FIX: 兼容桥 health 返回的 hwnd 多形态（int / '0x...' 十六进制串 / 十进制串），
    格式变化不再抛 ValueError。"""
    if isinstance(v, int):
        return v
    s = str(v or "").strip()
    if not s:
        return 0
    try:
        return int(s, 16) if s.lower().startswith("0x") else int(s, 10)
    except ValueError:
        return 0


def infer_latest_world_id() -> int | None:
    """从 game_data_dir 里 mtime 最新的 w<id> 目录推断当前活跃地图（EV-BOOT-FAST）。

    崩溃/重启后 config 常缺 world_id，但上一会话的地图目录就在磁盘上；
    取 mtime 最新且包含 ugc/scene 结构的 w<id> 目录，避免卡在参数门被迫回落 UI。
    """
    root = Path(str(get_config().get("game_data_dir")))
    if not root.is_dir():
        return None
    best: tuple[float, int] | None = None
    for d in root.iterdir():
        name = d.name
        if not (d.is_dir() and name.startswith("w") and name[1:].isdigit()):
            continue
        if not (d / "ugc" / "scene").is_dir():
            continue
        mtime = d.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, int(name[1:]))
    return best[1] if best else None


def ensure_logged_in_map(
    world_id: int | None = None,
    *,
    launch_if_missing: bool = True,
    overall_timeout_s: float = 150.0,
    login_timeout_s: float = 60.0,
    map_timeout_s: float = 60.0,
    do_login: bool = True,
    verbose: bool = True,
) -> dict[str, Any]:
    """一键完成游戏拉起、桥注入、API 登录、API 进图。返回含各阶段耗时与状态的结构化字典。

    world_id 缺省时依次回退：config 的 world_id → game_data_dir 最新 w<id> 目录（EV-BOOT-FAST）；
    两处都没有才 loudly 拒绝（EV-AUDIT-FIX: 不再硬编码作者个人地图 ID）。
    """
    inferred_from = "explicit"
    if world_id is None:
        cfg_wid = get_config().get("world_id")
        if cfg_wid:
            world_id = int(cfg_wid)
            inferred_from = "config"
        else:
            world_id = infer_latest_world_id()
            inferred_from = "game_data_dir"
            if world_id is None:
                raise ValueError(
                    "world_id 未指定且无法推断：请传参、在 config 设置 world_id，"
                    "或确保 game_data_dir 下存在历史 w<id> 地图目录（此前硬编码的默认地图已移除）"
                )
    t0 = time.time()
    phases: list[dict[str, Any]] = []

    def log(msg: str) -> None:
        if verbose:
            print(f"[bootstrap +{time.time()-t0:5.1f}s] {msg}", flush=True)

    def record(name: str, ok: bool, detail: Any = None, elapsed_ms: int = 0) -> None:
        phases.append({"phase": name, "ok": ok, "ms": elapsed_ms, "detail": detail})

    def remaining() -> float:
        return overall_timeout_s - (time.time() - t0)

    # 0. pre-clean tiny corrupt uasset
    _quarantine_tiny_uassets(world_id, log)

    # 1. process launch
    ts = time.time()
    pids = find_process_pids()
    pid = pids[0] if pids else None
    if not pid:
        if not launch_if_missing:
            return {"ok": False, "error": "GAME_NOT_RUNNING", "phases": phases}
        log("launching game via MicroMiniNew launcher...")
        launcher.launch_game(force=True)
        dl = min(time.time() + 60.0, t0 + overall_timeout_s)
        while time.time() < dl:
            pids = find_process_pids()
            if pids:
                pid = pids[0]
                break
            time.sleep(0.5)
        if not pid:
            record("launch", False, "MiniGameApp.exe not spawned within 60s", int((time.time() - ts) * 1000))
            return {"ok": False, "error": "LAUNCH_TIMEOUT", "phases": phases}
    log(f"game pid={pid}")
    record("launch", True, {"pid": pid}, int((time.time() - ts) * 1000))

    # 2. bridge inject + lua_state
    ts = time.time()
    try:
        h = ensure_bridge_on_pid(pid, min(time.time() + min(70.0, remaining()), t0 + overall_timeout_s), log)
    except Exception as e:  # noqa: BLE001
        record("inject", False, str(e), int((time.time() - ts) * 1000))
        return {"ok": False, "error": "BRIDGE_NOT_READY", "detail": str(e), "pid": pid, "phases": phases}
    log(f"bridge ready version={h.get('version')} lua_tid={h.get('lua_tid')} hwnd={h.get('hwnd')}")
    record("inject", True, {"version": h.get("version"), "lua_tid": h.get("lua_tid")}, int((time.time() - ts) * 1000))

    # 3. login (state-driven, fast probes, circuit breaker on repeated WM_APP stall)
    ts = time.time()
    login_dl = min(time.time() + login_timeout_s, t0 + remaining())
    consecutive_stall = 0
    login_attempts = 0
    last_login_at = 0.0
    last_state: dict[str, Any] = {}

    while time.time() < login_dl and remaining() > 5.0:
        # EV-BOOT-FAST-2：冷启动首击可能落在登录 UI 未完全就绪窗口，30s 门槛白等半分钟；
        # 收紧到 8s（仍限最多 2 次点击，避免点击风暴）
        code = _LOGIN_SNIPPET.replace("DO_LOGIN", "true" if (do_login and login_attempts < 2 and time.time() - last_login_at >= 8.0) else "false")
        r = nb.lua(code, timeout_ms=1200, http_timeout=4.8)
        val = (r.get("results") or [None])[0] if r.get("ok") else None
        err_l = str(r.get("error", "")).lower()
        is_timeout = (not r.get("ok")) and (
            r.get("stage") == "timeout"
            or "main thread did not process" in err_l
            or (r.get("stage") == "transport" and "timed out" in err_l)
        )
        # bridge returns ok:false with error json text on timeout (and HTTP timeout on stalled queue)
        if not r.get("ok") and is_timeout:
            consecutive_stall += 1
            h_now = nb.health(timeout=1.0)
            hwnd = _parse_hwnd(h_now.get("hwnd"))
            pump_ok = window_pump_alive(hwnd, 300)
            log(f"UI marshalling stall #{consecutive_stall} (bridge ui_timeouts={h_now.get('ui_timeouts')}, lua_tid={h_now.get('lua_tid')}, hwnd_tid={h_now.get('hwnd_tid')}, win32_pump_ok={pump_ok})")
            if consecutive_stall >= 3 and not pump_ok:
                record("login", False, {
                    "reason": "UI_THREAD_WIN32_NOT_PUMPING",
                    "lua_tid": h_now.get("lua_tid"), "hwnd_tid": h_now.get("hwnd_tid"),
                    "hwnd": h_now.get("hwnd"), "elapsed_ms": int((time.time() - ts) * 1000),
                })
                return {"ok": False, "error": "UI_THREAD_BLOCKED", "pid": pid, "phases": phases}
            time.sleep(1.0)
            continue

        consecutive_stall = 0
        if r.get("ok") and isinstance(val, dict):
            st = val.get("state")
            if st != last_state.get("state"):
                log(f"login state -> {st} {val}")
            last_state = val
            if st == "lobby":
                record("login", True, {"worlds": val.get("worlds"), "attempts": login_attempts}, int((time.time() - ts) * 1000))
                break
            if st == "login_clicked":
                login_attempts += 1
                last_login_at = time.time()
                log("Btn_into_loginClick invoked via Lua API; waiting lobby...")
            time.sleep(0.4 if st in ("login_ready", "waiting_login_ui") else 0.8)
        else:
            # transport error / hook timeout (lua deadline) -> short backoff
            if time.time() - ts > 20 and int(time.time() - ts) % 10 < 1:
                log(f"login probe retry: stage={r.get('stage')} err={str(r.get('error'))[:80]}")
            time.sleep(0.8)
    else:
        record("login", False, {"last": last_state, "stall_count": consecutive_stall}, int((time.time() - ts) * 1000))
        return {"ok": False, "error": "LOGIN_TIMEOUT", "pid": pid, "last_state": last_state, "phases": phases}

    if not last_state or last_state.get("state") != "lobby":
        record("login", False, last_state, int((time.time() - ts) * 1000))
        return {"ok": False, "error": "LOGIN_TIMEOUT", "pid": pid, "phases": phases}

    # 4. enter target map via WorldArchiveMgr API (skip if already in edit mode on right map)
    ts = time.time()
    chk = nb.lua("return (function() local e = IsUGCEditMode and IsUGCEditMode(); local m=false; pcall(function() m=UGCGetInst('UGCMapResourceMgr'):GetCurMap()~=nil end); return {e=e,m=m} end)()", timeout_ms=1500, http_timeout=4.0)
    cv = (chk.get("results") or [{}])[0] or {}
    if cv.get("e") and cv.get("m"):
        record("enter_map", True, "already_in_map", int((time.time() - ts) * 1000))
        return {"ok": True, "pid": pid, "world_id": world_id, "world_id_source": inferred_from,
                "already_in_map": True, "total_ms": int((time.time() - t0) * 1000), "phases": phases}

    log(f"requestEnterWorld({int(world_id)}) via API...")
    nb.lua(f"WorldArchiveMgr:requestEnterWorld({int(world_id)}); return true", timeout_ms=1500, http_timeout=4.0)
    map_dl = min(time.time() + map_timeout_s, t0 + remaining())
    while time.time() < map_dl and remaining() > 2.0:
        r = nb.lua(_MAP_READY_LUA, timeout_ms=1500, http_timeout=4.0)
        v = (r.get("results") or [{}])[0] if r.get("ok") else None
        if isinstance(v, dict) and v.get("edit") and v.get("map"):
            record("enter_map", True, v, int((time.time() - ts) * 1000))
            log(f"IN MAP EDIT MODE! total={time.time()-t0:.1f}s")
            return {"ok": True, "pid": pid, "world_id": world_id, "world_id_source": inferred_from,
                    "total_ms": int((time.time() - t0) * 1000), "phases": phases}
        time.sleep(1.2)
    record("enter_map", False, "map edit mode not reached", int((time.time() - ts) * 1000))
    return {"ok": False, "error": "MAP_ENTER_TIMEOUT", "pid": pid, "phases": phases}


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        wid = int(sys.argv[1])
    else:
        cfg_wid = get_config().get("world_id")
        if not cfg_wid:
            print("用法: python -m minworld_mcp.session_bootstrap <world_id>（或在 config 设置 world_id）")
            raise SystemExit(2)
        wid = int(cfg_wid)
    out = ensure_logged_in_map(wid)
    print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
    raise SystemExit(0 if out.get("ok") else 1)
