"""Recipe: bridge_recover — dead process -> launch -> inject -> login -> enter map.

Thin orchestrating wrapper over the proven session_bootstrap chain (cold start ~31.7s,
hot ~11.5s measured). Heavy lifting stays in minworld_mcp.session_bootstrap; this recipe
adds the contract (probe/preconditions/escalate) and router-addressable intent tags.

Boundary: recovers the game process and enters a map. Does NOT create worlds; does NOT
guarantee editor-canvas state (see map_create_insert boundary).
"""
from __future__ import annotations

import time
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "bridge_recover",
    "intent_tags": ["bridge_recover", "game_launch", "session_recover"],
    "intent": "Ensure the game is running with bridge injected and a map entered: launch if missing, inject, API login, requestEnterWorld.",
    "intent_zh": "游戏进程死亡/未启动时一键恢复：拉起→桥注入→API 登录→进图",
    "capability_boundary": (
        "End state = in a map (gameplay or editor depending on the target world). "
        "Does NOT create worlds; does NOT switch maps when already inside one (in-map switch needs QuitWorld, unverified)."
    ),
    "preconditions": {},
    "postconditions": {"bridge_online": True, "cur_map": True},
    "version_probe": "probe_v0",
    "verified": ["EV-BOOT-FAST/FAST-2", "EV-API-LOGIN-LOOP 3/3", "§6.26 requestEnterWorld"],
    "confirm_required": False,  # recovery, no data mutation beyond normal login flow
}


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """L0: launcher + bootstrap modules importable (no game process needed for this check)."""
    try:
        from minworld_mcp import launcher, session_bootstrap  # noqa: F401
        return {"ok": True, "status": "verified"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": "version_drift", "reason": f"{type(e).__name__}: {e}"[:160]}


def run(params: dict[str, Any]) -> dict[str, Any]:
    from minworld_mcp import brief, session_bootstrap as sb
    t0 = time.monotonic()
    world_id = params.get("world_id")
    pids = sb.find_process_pids()
    recovered = {"process_was_down": not pids}
    res = sb.ensure_logged_in_map(world_id=world_id, launch_if_missing=True)
    bs = brief.build_brief().get("map_state") or {}
    ok = bool(bs.get("cur_map")) and bool(bs.get("bridge_online"))
    out: dict[str, Any] = {
        "status": "completed" if ok else "partial",
        "recipe_id": RECIPE["id"],
        "steps": [{"step": "ensure_logged_in_map", "ok": ok,
                   "detail": {"phases": res.get("phases") if isinstance(res, dict) else None,
                              "world_id": bs.get("cur_world"), "world_id_source": res.get("world_id_source") if isinstance(res, dict) else None}},
                  {"step": "map_state_assert", "ok": ok, "detail": {"cur_map": bs.get("cur_map"),
                                                                    "bridge_online": bs.get("bridge_online")}}],
        "verify": {"postconditions": RECIPE["postconditions"]} if ok else None,
        "outputs": {"recovered": recovered, "world_id": bs.get("cur_world")},
        "elapsed_ms": round((time.monotonic() - t0) * 1000),
    }
    if not ok:
        out["escalate"] = {"reason": "recovery chain incomplete",
                           "context_pack": ["session_bootstrap.ensure_logged_in_map", "registry §4/§6.26"],
                           "map_state": bs}
    return out
