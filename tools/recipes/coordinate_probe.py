"""Recipe: coordinate_probe — player-anchored coordinate computation (pure logic + brief).

Reads brief.map_state.player_pos, computes facing-projected offsets. No world mutation;
safe as a routing dependency for insert recipes.

Boundary: gameplay-state player probe; fails cleanly (precondition_failed) when player
position is unavailable (death screen edge cases) - caller escalates.
"""
from __future__ import annotations

import json
import math
import time
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "coordinate_probe",
    "intent_tags": ["coordinate_probe", "player_pos", "world_context"],
    "intent": "Read host player position + facing vector and compute facing-projected offsets (relative placement for insert verification).",
    "intent_zh": "读取玩家坐标与朝向，计算朝向投影偏移（插入验证的基准坐标，纯计算无副作用）",
    "capability_boundary": "Pure computation over brief/Actor service. Does NOT create objects, does NOT teleport.",
    "preconditions": {"bridge_online": True},
    "postconditions": {},
    "version_probe": "probe_v0",
    "verified": ["2027-01-02 EV-T1-CANVAS player_anchor step"],
    "confirm_required": False,
}

_POS_LUA = (
    "local A=package.loaded['luascript.ugc.framework.services.Actor']; "
    "local P=package.loaded['luascript.ugc.framework.services.trigger.Player']; "
    "local u=nil; if P and P.GetHostUin then pcall(function() u=P:GetHostUin() end) end; "
    "if not u then u=1528213181 end; "
    "local out={uin=tostring(u)}; "
    "if A then pcall(function() local _,x,y,z=nil,A:GetPosition(u); out.px,out.py,out.pz=tonumber(x),tonumber(y),tonumber(z) end); "
    "pcall(function() local d=A:GetFaceDirection(u); if d then out.dx,out.dz=tonumber(d.x),tonumber(d.z) end end) end; "
    "out.pos_ok=(out.px~=nil); "
    "return JSON:encode(out)"
)


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    from minworld_mcp import native_bridge
    r = native_bridge.lua(_POS_LUA, timeout_ms=5000, http_timeout=3.0)
    if not r.get("ok"):
        return {"ok": False, "status": "version_drift", "reason": str(r.get("error"))[:160]}
    val = json.loads((r.get("results") or ["{}"])[0])
    ok = val.get("pos_ok") is True
    return {"ok": ok, "status": "verified" if ok else "player_unavailable", "detail": val}


def compute(px: float, py: float, pz: float, dx: float, dz: float,
            forward: float = 2.5, right: float = 0.0, up: float = 0.0) -> dict[str, Any]:
    """Facing-projected offset (yaw=0 faces +Z; clockwise from above, matching stdlib rules)."""
    hl = math.sqrt(dx * dx + dz * dz) or 1.0
    ux, uz = dx / hl, dz / hl
    # forward along facing, right = facing rotated -90deg (clockwise top view)
    rx, rz = uz, -ux
    return {"position": [px + ux * forward + rx * right, py + up, pz + uz * forward + rz * right],
            "facing_unit": [round(ux, 4), round(uz, 4)]}


def run(params: dict[str, Any]) -> dict[str, Any]:
    from minworld_mcp import native_bridge
    t0 = time.monotonic()
    r = native_bridge.lua(_POS_LUA, timeout_ms=8000)
    if not r.get("ok"):
        return {"status": "version_drift", "recipe_id": RECIPE["id"],
                "escalate": {"level": "version_drift", "reason": str(r.get("error"))[:200]},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    val = json.loads((r.get("results") or ["{}"])[0])
    if val.get("pos_ok") is not True:
        return {"status": "precondition_failed", "recipe_id": RECIPE["id"],
                "escalate": {"level": "precondition_failed",
                             "reason": "player position unavailable (death screen? respawn first)",
                             "context_pack": {"uin": val.get("uin")}},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    out = compute(val["px"], val["py"], val["pz"], val.get("dx") or 0.0, val.get("dz") or 0.0,
                  forward=float(params.get("forward", 2.5)),
                  right=float(params.get("right", 0.0)), up=float(params.get("up", 0.0)))
    return {"status": "completed", "recipe_id": RECIPE["id"], "steps": [], "verify": {"postconditions": {}},
            "outputs": {"player_pos": [val["px"], val["py"], val["pz"]], "uin": val.get("uin"), **out},
            "elapsed_ms": round((time.monotonic() - t0) * 1000)}
