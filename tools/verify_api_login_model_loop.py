# -*- coding: utf-8 -*-
"""EV-API-LOGIN-LOOP：重复「进程重启 → 纯 API 登录进图 → 快速坐标插模」稳定性验证。

零 UI 点击、零 FGUI、零云上传。每轮：
  1) 终止当前 MiniGameApp.exe（模拟崩溃后恢复路径，强制回到登录页）；
  2) MicroMiniNew.exe 启动链 → session_bootstrap.ensure_logged_in_map() 纯 API 登录+进图；
  3) brief.map_state 校验 in_map=True；
  4) 单次 Lua 事务：CreatePrefabInstObject(指定坐标) + SetModel(UGCObj_...) 快速插入模型；
  5) 几何回读（submesh/finished/model/pos）+ 可选截图；
  6) GO:Destroy 清理实验对象。

用法：
  python tools/verify_api_login_model_loop.py --rounds 3
  python tools/verify_api_login_model_loop.py --rounds 3 --screenshot-every-round
"""
from __future__ import annotations

import argparse
import ctypes
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from minworld_mcp import brief, config, launcher, native_bridge as nb, session_bootstrap as sb, winops

DEFAULT_MODEL = "UGCObj_s_7726156605184978621_9323"  # OpenGameArt CC0 Sendagaya Shino v2
PROCESS_TERMINATE = 0x0001


def _terminate_game(timeout: float = 15.0) -> dict:
    """终止游戏进程以进入登录恢复路径（仅 MiniGameApp.exe）。"""
    pids = sb.find_process_pids()
    if not pids:
        return {"terminated": [], "already_down": True}
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    done = []
    for pid in pids:
        h = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if h:
            k32.TerminateProcess(h, 0)
            k32.CloseHandle(h)
            done.append(pid)
    dl = time.time() + timeout
    while time.time() < dl and sb.find_process_pids():
        time.sleep(0.25)
    return {"terminated": done, "already_down": False,
            "exited": not bool(sb.find_process_pids())}


def _wait_game_process(timeout: float = 60.0) -> int | None:
    dl = time.time() + timeout
    while time.time() < dl:
        pids = sb.find_process_pids()
        if pids:
            return pids[0]
        time.sleep(0.4)
    return None


INSERT_LUA = r"""
local GO = package.loaded['luascript.ugc.framework.services.GameObjectService']
local wid = Service.World:GetWorldId(nil)
local t0 = os.clock()
local pos = {__X__, __Y__, __Z__}
local obj = GO:CreatePrefabInstObject('cube', wid, pos[1], pos[2], pos[3], true)
-- 必须走 Model 组件包装层（cmp:SetCustomModel(true) + cmp:SetModel），
-- 裸 smc:SetModel 在冷启动缓存未预热时会回退到 cube 默认网格（sub=3, EV-API-LOGIN-LOOP）
local cmp = obj:GetComponent('Model')
cmp:SetCustomModel(true)
local ok, r = pcall(function() return cmp:SetModel('__MODEL__') end)
local smc = obj:GetActor():SureModelComponent()
return JSON:encode({
  id = tostring(obj:GetId()), ok = tostring(ok), r = tostring(r),
  pos = tostring(obj:GetActor():getPosition()),
  sub = smc:GetSubmeshNum(), fin = smc:IsLoadModelFinished(),
  lua_ms = (os.clock() - t0) * 1000.0
})
"""

VERIFY_LUA = r"""
local gm = UGCGetInst('GameObjectMgr')
local o = gm:GetGameObject(__ID__)
if not o then return JSON:encode({found=false}) end
local smc = o:GetActor():SureModelComponent()
return JSON:encode({found=true, model=tostring(smc:GetModel()),
  sub=smc:GetSubmeshNum(), fin=smc:IsLoadModelFinished(),
  pos=tostring(o:GetActor():getPosition())})
"""

DESTROY_LUA = r"""
local GO = package.loaded['luascript.ugc.framework.services.GameObjectService']
pcall(function() GO:Destroy(__ID__) end)
local gm = UGCGetInst('GameObjectMgr')
return JSON:encode({still_exists = (gm:GetGameObject(__ID__) ~= nil)})
"""


def _lua_json(code: str) -> dict:
    r = nb.lua(code, timeout_ms=8000, http_timeout=12.0)
    if not r.get("ok"):
        raise RuntimeError(f"lua error: {r.get('stage')} {str(r.get('error'))[:200]}")
    v = (r.get("results") or [None])[0]
    return json.loads(v) if isinstance(v, str) else (v or {})


def run_round(round_no: int, model_str: str, shot_dir: Path, take_shot: bool) -> dict:
    t0 = time.time()
    out: dict = {"round": round_no, "ok": False}

    # 1. 终止上一轮进程（首轮若未运行则跳过）
    k = _terminate_game()
    out["kill"] = k
    if not k.get("exited"):
        out["error"] = "GAME_TERMINATE_FAILED"
        return out

    # 2. 启动链 + 纯 API 登录进图
    launch = launcher.launch_game(force=True)
    pid = _wait_game_process()
    if not pid:
        out["error"] = "GAME_SPAWN_TIMEOUT"
        return out
    out["pid"] = pid
    out["launcher"] = launch.get("launched")

    boot = sb.ensure_logged_in_map(overall_timeout_s=180)
    out["boot"] = {"ok": boot.get("ok"), "total_ms": boot.get("total_ms"),
                   "world_id": boot.get("world_id"), "world_id_source": boot.get("world_id_source"),
                   "phases": [{"phase": p["phase"], "ok": p["ok"], "ms": p["ms"]} for p in boot.get("phases", [])]}
    if not boot.get("ok"):
        out["error"] = f"BOOT_FAILED: {boot.get('error')}"
        return out

    # 3. brief 地图态校验
    ms = brief.build_brief().get("map_state") or {}
    out["map_state"] = ms
    if not ms.get("in_map"):
        out["error"] = "BRIEF_NOT_IN_MAP"
        return out

    # 4. 快速坐标插模（单次 Lua 事务；冷启动先以已知 GetModelZipFileResType 触发资源包解析预热）
    # 进程重启会重置 objid 分配器；GO:Destroy 的渲染幽灵可能与同 id 复用冲突（EV-API-LOGIN-LOOP），
    # 故每轮先创建+销毁一枚哨兵对象推进 id，保证本轮坐标对象 id 与上一轮不同
    sentinel = _lua_json("""
local GO=package.loaded['luascript.ugc.framework.services.GameObjectService']
local wid=Service.World:GetWorldId(nil)
local o=GO:CreatePrefabInstObject('cube', wid, -20, 7, -20, true)
local id=tostring(o:GetId())
GO:Destroy(o:GetId())
return JSON:encode({sentinel_id=id})
""")
    out["sentinel_id"] = sentinel.get("sentinel_id")
    x = round(-6.0 + (round_no % 4) * 0.7, 2)
    y, z = 7.0, -2.0
    t_ins = time.time()
    model_id = model_str[len("UGCObj_"):] if model_str.startswith("UGCObj_") else model_str
    uasset = (Path(str(config.get_config()["game_data_dir"]))
              / f"w{int(boot['world_id'])}" / "ugc" / "scene" / "assets" / "obj"
              / f"{model_id}.uasset").as_posix()
    _lua_json(f"return JSON:encode({{zipType=tostring(UgcAssetMgr:GetModelZipFileResType('{uasset}', true))}})")
    code = (INSERT_LUA.replace("__X__", str(x)).replace("__Y__", str(y))
            .replace("__Z__", str(z)).replace("__MODEL__", model_str))
    inserted = _lua_json(code)
    insert_wall_ms = (time.time() - t_ins) * 1000.0
    out["insert"] = inserted
    out["insert_wall_ms"] = round(insert_wall_ms, 2)
    obj_id = inserted.get("id")
    if inserted.get("ok") != "true" or not obj_id:
        out["error"] = "INSERT_CALL_FAILED"
        return out

    # 5. 几何回读（冷启动 UGC 资源缓存预热：sub=3 表示回退默认网格，需间隔重发 SetModel）
    vcode = VERIFY_LUA.replace("__ID__", obj_id)
    retry_lua = (f"local gm=UGCGetInst('GameObjectMgr'); local o=gm:GetGameObject({obj_id}); "
                 f"if o then local c=o:GetComponent('Model'); c:SetCustomModel(true); c:SetModel('{model_str}') end; "
                 f"return JSON:encode({{retried=true}})")
    verified, poll_n, retries = {}, 0, 0
    t_verify = time.time()
    for poll_n in range(1, 16):
        verified = _lua_json(vcode)
        if (verified.get("found") is True and verified.get("model") == model_str
                and verified.get("sub") == 1 and verified.get("fin") is True):
            break
        # 冷缓存未解析时每秒重发一次 SetModel（最多 14 次）
        _lua_json(retry_lua)
        retries += 1
        time.sleep(1.0)
    out["verify"] = verified
    out["verify_polls"] = poll_n
    out["verify_retries"] = retries
    out["verify_ms"] = round((time.time() - t_verify) * 1000.0, 1)
    out["geometry_ok"] = (verified.get("found") is True
                          and verified.get("model") == model_str
                          and verified.get("sub") == 1
                          and verified.get("fin") is True)
    if take_shot:
        _p, path, _info = winops.screenshot_game()
        out["screenshot"] = str(path) if path else None
        shot_dir.mkdir(parents=True, exist_ok=True)
        if path:
            dst = shot_dir / f"api_login_loop_r{round_no}.png"
            dst.write_bytes(path.read_bytes())
            out["screenshot"] = str(dst)

    # 6. 清理（GO:Destroy 为异步，轮询至 GetGameObject 返回 nil）
    dcode = DESTROY_LUA.replace("__ID__", obj_id)
    cleanup = {}
    for _ in range(8):
        cleanup = _lua_json(dcode)
        if cleanup.get("still_exists") is False:
            break
        time.sleep(0.25)
    out["cleanup"] = cleanup
    out["total_ms"] = round((time.time() - t0) * 1000.0, 1)
    out["ok"] = out["geometry_ok"] and out["cleanup"].get("still_exists") is False
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--screenshot-every-round", action="store_true")
    ap.add_argument("--output", default="runtime/eval/api_login_model_loop.json")
    args = ap.parse_args()

    shot_dir = ROOT / "runtime" / "screenshots"
    results = []
    for i in range(1, args.rounds + 1):
        print(f"=== ROUND {i}/{args.rounds} ===", flush=True)
        r = run_round(i, args.model, shot_dir, args.screenshot_every_round or i == 1)
        results.append(r)
        print(json.dumps({"round": r["round"], "ok": r["ok"],
                          "boot_ms": (r.get("boot") or {}).get("total_ms"),
                          "insert_ms": r.get("insert_wall_ms"),
                          "geometry_ok": r.get("geometry_ok"),
                          "error": r.get("error")}, ensure_ascii=False), flush=True)
        if not r["ok"]:
            print(f"ROUND {i} FAILED, stop.", flush=True)
            break

    boot_ms = [r["boot"]["total_ms"] for r in results if r.get("ok") and (r.get("boot") or {}).get("total_ms")]
    ins_ms = [r["insert_wall_ms"] for r in results if r.get("ok") and r.get("insert_wall_ms")]
    report = {
        "rounds_run": len(results),
        "rounds_ok": sum(1 for r in results if r.get("ok")),
        "all_ok": bool(results) and all(r.get("ok") for r in results),
        "boot_ms": {"values": boot_ms, "mean": round(statistics.mean(boot_ms), 1) if boot_ms else None,
                    "max": max(boot_ms) if boot_ms else None},
        "insert_ms": {"values": ins_ms, "mean": round(statistics.mean(ins_ms), 1) if ins_ms else None,
                      "max": max(ins_ms) if ins_ms else None},
        "model": args.model,
        "rounds": results,
    }
    out_path = ROOT / args.output
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("REPORT:", out_path, json.dumps({k: report[k] for k in ("rounds_run", "rounds_ok", "all_ok", "boot_ms", "insert_ms")}, ensure_ascii=False), flush=True)
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
