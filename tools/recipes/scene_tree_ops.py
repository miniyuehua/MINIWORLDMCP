"""Recipe: scene_tree_ops — official UGC3 editor tool-surface chain over the prefab data layer.

init_session -> create_prefab -> add_node -> set_transform -> remove_node(confirm).

Capability boundary: operates on the prefab DATA layer (data/w<uin>/scenetree/prefab).
Removal is persisted reliably (root fix for GO:Destroy ghosts). This recipe does NOT
instantiate runtime GO objects and does NOT touch the gameplay map save.
"""
from __future__ import annotations

import json
import time
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "scene_tree_ops",
    "intent_tags": ["ugc3_scene_tree", "scene_tree_add", "scene_tree_remove", "scene_tree_transform"],
    "intent": "Operate the official UGC3 editor scene tree (prefab data layer): ensure session, create prefab, add/remove nodes, set transforms.",
    "intent_zh": "官方 UGC3 编辑器场景树数据层操作：会话→建prefab→加节点→变换→删节点（confirm 门控，落盘可靠）",
    "capability_boundary": (
        "Prefab data layer only. Does NOT create runtime renderable objects and does NOT enter editor canvas. "
        "Requires init_session with owner uin (default 1528213181)."
    ),
    "preconditions": {"bridge_online": True},
    "postconditions": {"scene_tree_consistent": True},
    "version_probe": "probe_v0",
    "verified": ["2027-01-02 EV-MAP-CREATE scene tree 6/6"],
    "confirm_required": False,  # remove_node carries its own confirm=true argument gate
}

_PING_LUA = "local R=package.loaded['luascript.ugc.mcp.tools.ToolRegistry']; return JSON:encode({reg=type(R), ping=(R and R:GetInst().tools['ping'].run({}).pong or nil)})"


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    from minworld_mcp import native_bridge
    r = native_bridge.lua(_PING_LUA, timeout_ms=5000, http_timeout=3.0)
    if not r.get("ok"):
        return {"ok": False, "status": "version_drift", "reason": str(r.get("error"))[:160]}
    val = json.loads((r.get("results") or ["{}"])[0])
    ok = val.get("reg") == "table" and val.get("ping") == "ok"
    return {"ok": ok, "status": "verified" if ok else "version_drift", "detail": val}


def _lua_table(obj: Any) -> str:
    """Python -> Lua table literal (quote-safe; avoids JSON-in-Lua syntax collisions)."""
    if obj is None:
        return "nil"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float)):
        return repr(obj)
    if isinstance(obj, str):
        return "'" + obj.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"
    if isinstance(obj, dict):
        return "{" + ", ".join(f"[{_lua_table(str(k))}] = {_lua_table(v)}" for k, v in obj.items()) + "}"
    if isinstance(obj, (list, tuple)):
        return "{" + ", ".join(_lua_table(v) for v in obj) + "}"
    raise TypeError(f"unsupported type {type(obj)}")


def _tool(name: str, args: dict[str, Any], timeout_ms: int = 12000) -> dict[str, Any]:
    from minworld_mcp import native_bridge
    lua = ("local R=package.loaded['luascript.ugc.mcp.tools.ToolRegistry']; "
           "local t=R:GetInst().tools['" + name + "']; "
           "local ok,r=pcall(function() return t.run(ARGS) end); "
           "return JSON:encode({ok=ok, r=(ok and r or tostring(r):gsub('[\\r\\n]+',' '):sub(1,300))})")
    lua = lua.replace("ARGS", _lua_table(args))
    r = native_bridge.lua(lua, timeout_ms=timeout_ms)
    if not r.get("ok"):
        raise RuntimeError(f"tool bridge error: {str(r.get('error'))[:200]}")
    out = json.loads((r.get("results") or ["{}"])[0])
    inner = out.get("r")
    if out.get("ok") is not True:
        raise RuntimeError(f"tool {name} rpc error: {json.dumps(inner, ensure_ascii=False)[:200]}")
    return inner if isinstance(inner, dict) else {"value": inner}


def run(params: dict[str, Any]) -> dict[str, Any]:
    """ops: ordered list from params['ops'], e.g.
    [{"op":"create_prefab","name":"x"}, {"op":"add_node","name":"n"},
     {"op":"set_transform","position":[x,y,z]}, {"op":"remove_node"}]
    Each op feeds the next's ids automatically (pointer chain, program traversal).
    """
    from minworld_mcp import brief as _brief
    t0 = time.monotonic()
    steps: list[dict[str, Any]] = []
    owid = int(params.get("owid", 1528213181))
    bs = _brief.build_brief().get("map_state") or {}
    cur = int(bs.get("cur_world") or 0)

    st = _tool("mcp_status", {})
    steps.append({"step": "mcp_status", "ok": st.get("prefab_logged_on") is True, "detail": {"logged_on": st.get("prefab_logged_on")}})
    if st.get("prefab_logged_on") is not True:
        init = _tool("init_session", {"owid": owid, "uin": owid})
        # init_session may report skill_session subsystem errors (harmless); judge by prefab_logged_on after re-check
        st2 = _tool("mcp_status", {})
        steps.append({"step": "init_session", "ok": st2.get("prefab_logged_on") is True,
                      "detail": {"logged_on": st2.get("prefab_logged_on"),
                                 "skill_session": (init.get("skill_session") or {}).get("code")}})
        st = st2

    prefab_uuid = params.get("prefab_uuid")
    node_uuid = None
    ops = params.get("ops") or []
    consistent = True
    try:
        if not prefab_uuid and any(o.get("op") in ("add_node", "set_transform", "remove_node") for o in ops):
            cp = _tool("create_prefab", {"owid": owid, "name": str(params.get("prefab_name", "recipe_prefab")), "classType": "Empty"})
            prefab_uuid = (cp.get("prefab") or {}).get("uuid")
            steps.append({"step": "create_prefab", "ok": bool(prefab_uuid), "detail": {"uuid": prefab_uuid}})
            if not prefab_uuid:
                consistent = False
        for op in ops:
            kind = op.get("op")
            if kind == "add_node":
                r = _tool("add_node", {"prefab_uuid": prefab_uuid, "owid": owid,
                                       "name": op.get("name", "node"), "node_type": op.get("node_type", "emptynode")})
                node_uuid = ((r.get("node") or {}).get("uuid")) or r.get("node_uuid")
                steps.append({"step": kind, "ok": bool(node_uuid), "detail": {"node": node_uuid}})
            elif kind == "set_transform":
                r = _tool("set_transform", {"prefab_uuid": prefab_uuid, "owid": owid, "node_uuid": node_uuid,
                                            "position": op.get("position", [0, 0, 0]),
                                            "rotation": op.get("rotation", [0, 0, 0]),
                                            "scale": op.get("scale", [1, 1, 1])})
                steps.append({"step": kind, "ok": "applied" in r, "detail": r.get("applied")})
            elif kind == "remove_node":
                if not op.get("confirm"):
                    steps.append({"step": kind, "ok": False, "detail": "op.confirm required (delete gate)"})
                    consistent = False
                    continue
                r = _tool("remove_node", {"prefab_uuid": prefab_uuid, "owid": owid,
                                          "node_uuid": node_uuid, "confirm": True})
                steps.append({"step": kind, "ok": r.get("removed") is True, "detail": r})
                node_uuid = None
            elif kind == "list_nodes":
                r = _tool("list_nodes", {"prefab_uuid": prefab_uuid, "owid": owid})
                steps.append({"step": kind, "ok": "total" in r, "detail": {"total": r.get("total")}})
            else:
                steps.append({"step": kind, "ok": False, "detail": "unknown op"})
                consistent = False
        if not ops:  # default self-check chain: create -> add -> transform -> remove
            cp = _tool("create_prefab", {"owid": owid, "name": "selfcheck_root", "classType": "Empty"})
            prefab_uuid = (cp.get("prefab") or {}).get("uuid")
            r = _tool("add_node", {"prefab_uuid": prefab_uuid, "owid": owid, "name": "selfcheck_node"})
            node_uuid = (r.get("node") or {}).get("uuid")
            _tool("set_transform", {"prefab_uuid": prefab_uuid, "owid": owid, "node_uuid": node_uuid,
                                    "position": [1, 2, 3]})
            rm = _tool("remove_node", {"prefab_uuid": prefab_uuid, "owid": owid, "node_uuid": node_uuid, "confirm": True})
            fin = _tool("list_nodes", {"prefab_uuid": prefab_uuid, "owid": owid})
            ok_chain = rm.get("removed") is True and fin.get("total") == 0
            steps.append({"step": "selfcheck_chain", "ok": ok_chain,
                          "detail": {"prefab": prefab_uuid, "removed": rm.get("removed"), "final_total": fin.get("total")}})
            consistent = consistent and ok_chain
            node_uuid = None
    except RuntimeError as e:
        steps.append({"step": "exception", "ok": False, "detail": str(e)[:300]})
        consistent = False

    status = "completed" if consistent else "partial"
    out = {"status": status, "recipe_id": RECIPE["id"], "steps": steps,
           "verify": {"postconditions": RECIPE["postconditions"]} if consistent else None,
           "elapsed_ms": round((time.monotonic() - t0) * 1000),
           "outputs": {"prefab_uuid": prefab_uuid, "cur_world": cur}}
    if status != "completed":
        out["escalate"] = {"reason": "scene tree chain incomplete", "tried": [s["step"] for s in steps],
                           "context_pack": ["master_index: lua_api.ToolRegistry.direct_call", "registry §6.26"]}
    return out
