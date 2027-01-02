"""Recipe: map_create_insert — create world -> enter -> route-C import -> near-player insert -> verify.

Contract-driven executable recipe (see RECIPE below). The router (tools/asset_router.py)
resolves intent tags, runs version_probe, checks preconditions against brief.map_state,
executes run(), and asserts postconditions before returning a structured contract result.

Capability boundary (read before any intent matching):
  - End state of this recipe is a GAMEPLAY world with a model mounted on a free GO
    object near the player. Data-layer verified (sub==1, fin==True).
  - CANNOT enter a UGC editor canvas (no verified API; see master_index entry
    lua_api.WorldArchiveMgr.ChangeWorldToEditorSceneWorld, status dead_end).
  - Gameplay state does NOT render free GO objects; visual confirmation requires an
    editor canvas (FGUI gated route).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "map_create_insert",
    "intent_tags": ["map_create", "model_insert", "route_c_import"],
    "intent": "Create a new world (worldtype param), enter it, import a .glb/.obj model via Route C pure APIs, mount it on a free GO object within player_pos proximity, verify sub==1/fin==True.",
    "intent_zh": "创建新地图并进入 → 路线C纯API导入模型 → 在玩家坐标周边插模 → 断言 sub==1 挂载成功",
    "capability_boundary": (
        "End state = gameplay world with data-layer mount verified. "
        "CANNOT enter UGC editor canvas (dead_end, escalate to LLM for FGUI route). "
        "Gameplay state does not render free GO objects - visual proof requires editor canvas."
    ),
    "preconditions": {"bridge_online": True},
    "postconditions": {"model_mounted": True, "near_player": True},
    "version_probe": "probe_v0",
    "verified": ["2027-01-02 EV-MAP-CREATE §6.26", "2027-01-02 EV-T1-CANVAS 5/5 stress"],
    "confirm_required": True,  # creates a real world entry in the account's world list
}

_PROBE_LUA = (
    "return JSON:encode({"
    "cur=tostring(WorldArchiveMgr:getCurWorldId()), "
    "mt=type(WorldArchiveMgr), "
    "go=type(package.loaded['luascript.ugc.framework.services.GameObjectService'])"
    "})"
)


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """L0 cheap probe (~50ms): bridge reachable + WAM/GO bindings alive. Cached by router 60s."""
    from minworld_mcp import native_bridge
    r = native_bridge.lua(_PROBE_LUA, timeout_ms=3000, http_timeout=3.0)
    if not r.get("ok"):
        return {"ok": False, "status": "version_drift", "reason": str(r.get("error"))[:160]}
    val = json.loads((r.get("results") or ["{}"])[0])
    ok = val.get("mt") == "userdata" and val.get("go") == "table"
    return {"ok": ok, "status": "verified" if ok else "version_drift",
            "detail": {"mt": val.get("mt"), "go": val.get("go"), "cur_world": val.get("cur")}}


def _lj(code: str, timeout_ms: int = 12000) -> dict[str, Any]:
    from minworld_mcp import native_bridge
    r = native_bridge.lua(code, timeout_ms=timeout_ms)
    if not r.get("ok"):
        raise RuntimeError(f"lua failed: {str(r.get('error'))[:300]}")
    return json.loads((r.get("results") or ["{}"])[0])


def _cur_worldid() -> int:
    return int(_lj("return JSON:encode({cur=tostring(WorldArchiveMgr:getCurWorldId())})")["cur"])


def _player_anchor() -> dict[str, Any]:
    """Read host player pos + facing via Actor service (gameplay-state correct source)."""
    lua = r"""
local A = package.loaded['luascript.ugc.framework.services.Actor']
local P = package.loaded['luascript.ugc.framework.services.trigger.Player']
local u = nil
if P and P.GetHostUin then pcall(function() u = P:GetHostUin() end) end
if not u then u = 1528213181 end
local out = {uin = tostring(u)}
if A then
  pcall(function() local _, x, y, z = nil, A:GetPosition(u); out.px, out.py, out.pz = tonumber(x), tonumber(y), tonumber(z) end)
  pcall(function() local d = A:GetFaceDirection(u); if d then out.dx, out.dz = tonumber(d.x), tonumber(d.z) end end)
end
out.pos_ok = (out.px ~= nil)
return JSON:encode(out)
"""
    return _lj(lua, timeout_ms=8000)


def _insert_at(wid: int, x: float, y: float, z: float, model_str: str, uasset_abs: str) -> dict[str, Any]:
    """Warm cache, push objid via sentinel, create + mount. Single Lua transaction."""
    lua = r"""
local out = {}
local wid = WIDNUM
local GO = package.loaded['luascript.ugc.framework.services.GameObjectService']
local s = GO:CreatePrefabInstObject('cube', wid, 0.5, 10, 0.5, true)
if s then s:Destroy() end
local okw, zt = pcall(function() return UgcAssetMgr:GetModelZipFileResType('UASSET', true) end)
out.warm = okw and tostring(zt) or ('ERR:' .. tostring(zt):gsub('[\r\n]+', ' '):sub(1, 120))
local obj = GO:CreatePrefabInstObject('cube', wid, IX, IY, IZ, true)
out.obj_id = tostring(obj:GetId())
local cmp = obj:GetComponent('Model')
cmp:SetCustomModel(true)
local ok, e = pcall(function() return cmp:SetModel('MODELSTR') end)
out.set_ok = ok and true or false
out.set_err = ok and nil or tostring(e):gsub('[\r\n]+', ' '):sub(1, 150)
return JSON:encode(out)
"""
    lua = (lua.replace("WIDNUM", str(wid)).replace("UASSET", uasset_abs)
              .replace("IX", repr(x)).replace("IY", repr(y)).replace("IZ", repr(z))
              .replace("MODELSTR", model_str))
    return _lj(lua, timeout_ms=15000)


def _verify(obj_id: str, model_str: str, max_polls: int = 10) -> dict[str, Any]:
    for _ in range(max_polls):
        v = _lj(r"""
local gm = UGCGetInst('GameObjectMgr')
local o = gm:GetGameObject(ID)
if not o then return JSON:encode({found = false}) end
local smc = o:GetActor():SureModelComponent()
return JSON:encode({found = true, sub = smc:GetSubmeshNum(), fin = smc:IsLoadModelFinished()})
""".replace("ID", obj_id), timeout_ms=8000)
        if v.get("found") and v.get("sub") == 1 and v.get("fin") is True:
            return {"found": True, "sub": 1, "fin": True, "mounted": True}
        time.sleep(1.0)
    return {"found": v.get("found") is True, "sub": v.get("sub"), "fin": v.get("fin"), "mounted": False}


def run(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the full chain. Contract result: {status, recipe_id, steps, verify, escalate, elapsed_ms}."""
    from minworld_mcp import config
    from minworld_mcp.route_c_local import import_obj_local
    from minworld_mcp.native_ops import dispatch

    t0 = time.monotonic()
    steps: list[dict[str, Any]] = []
    model_str_final: str | None = None

    def step(name: str, ok: bool, detail: Any) -> None:
        steps.append({"step": name, "ok": bool(ok), "detail": detail})

    try:
        # 1. create world
        world_type = int(params.get("world_type", 1))
        name = str(params.get("name", "ai_canvas"))[:24]
        c = _lj(r"""
local ok, r = pcall(function() return WorldArchiveMgr:requestCreateWorldNotEnter(WT, 'NAME', 0, 0, 0) end)
return JSON:encode({ok = ok, worldid = ok and tostring(r) or nil, err = ok and nil or tostring(r):gsub('[\r\n]+', ' '):sub(1, 150)})
""".replace("WT", str(world_type)).replace("NAME", name))
        if not c.get("ok"):
            return _result(steps, "partial", {"reason": "create_world failed", "detail": c}, t0)
        worldid = int(c["worldid"])
        step("create_world", True, {"worldid": worldid, "world_type": world_type, "name": name})

        # 2. enter world (poll cur_world switch, up to ~25s)
        _lj("return JSON:encode({enter=tostring(WorldArchiveMgr:requestEnterWorld(%d))})" % worldid)
        entered = False
        for _ in range(25):
            time.sleep(1.0)
            if _cur_worldid() == worldid:
                entered = True
                break
        step("enter_world", entered, {"worldid": worldid, "waited_s": 25 if not entered else None})
        if not entered:
            return _result(steps, "partial", {"reason": "world load timeout (25s)"}, t0)

        # 3. route-C import (data-layer only)
        model_path = params.get("model_path")
        if not model_path:
            return _result(steps, "precondition_failed",
                           {"reason": "model_path required"}, t0)
        imp = import_obj_local(model_path, name=str(params.get("model_name", "model")),
                               desc="router recipe", apply=False)
        reg = imp.get("registration", {})
        model_id = str(reg.get("id") or "")
        model_str_final = f"UGCObj_{model_id}"
        step("route_c_import", bool(model_id),
             {"model_id": model_id, "elapsed_ms": imp.get("elapsed_ms")})
        if not model_id:
            return _result(steps, "partial", {"reason": "import produced no registration id"}, t0)

        # 4. player-anchored position (near-player discipline)
        anchor = _player_anchor()
        if not anchor.get("pos_ok"):
            return _result(steps, "precondition_failed",
                           {"reason": "player position unavailable (death screen? respawn first)",
                            "anchor": anchor}, t0)
        dist = float(params.get("distance", 2.5))
        dx, dz = anchor.get("dx") or 0.0, anchor.get("dz") or 0.0
        hl = (dx * dx + dz * dz) ** 0.5 or 1.0
        ux, uz = dx / hl, dz / hl
        ix = anchor["px"] + ux * dist
        iy = anchor["py"]
        iz = anchor["pz"] + uz * dist
        step("player_anchor", True, {"pos": [anchor["px"], anchor["py"], anchor["pz"]],
                                     "insert_at": [round(ix, 3), iy, round(iz, 3)],
                                     "facing": [round(ux, 3), round(uz, 3)]})

        # 5. insert + verify
        uasset_abs = (Path(str(config.get_config()["game_data_dir"])) / f"w{worldid}"
                      / "ugc" / "scene" / "assets" / "obj" / f"{model_id}.uasset").as_posix()
        ins = _insert_at(worldid, ix, iy, iz, model_str_final, uasset_abs)
        step("insert", bool(ins.get("set_ok")), ins)
        ver = _verify(ins["obj_id"], model_str_final)
        step("verify", bool(ver.get("mounted")), ver)

        near_player = ver.get("mounted") is True
        result = _result(steps, "completed" if near_player else "partial", None, t0)
        result["outputs"] = {"worldid": worldid, "obj_id": ins["obj_id"],
                             "model_str": model_str_final, "insert_at": [ix, iy, iz]}
        return result
    except RuntimeError as e:
        step("exception", False, str(e)[:300])
        # escalate with context for LLM triage
        return _result(steps, "partial", {"reason": str(e)[:300]}, t0)
    except Exception as e:  # noqa: BLE001
        step("exception", False, f"{type(e).__name__}: {e}"[:300])
        return _result(steps, "failed", {"reason": f"{type(e).__name__}: {e}"[:200]}, t0)


def _result(steps: list, status: str, escalate: dict | None, t0: float) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": status,
        "recipe_id": RECIPE["id"],
        "steps": steps,
        "verify": {"postconditions": RECIPE["postconditions"]} if status == "completed" else None,
        "escalate": escalate,
        "elapsed_ms": round((time.monotonic() - t0) * 1000),
    }
    if status not in ("completed",):
        out["escalate"] = escalate or {"reason": "postcondition not met", "tried": [s["step"] for s in steps]}
        out["escalate"].setdefault("context_pack", ["master_index: map_create_insert chain entries", "registry §6.26"])
    return out
