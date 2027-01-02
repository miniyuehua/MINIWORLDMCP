"""Recipe: block_write_batch — verified block placement via stdlib block service (read-back verified).

Primary path: native_stdlib ops.place_batch (luascript.ugc.framework.services.Block) with
read-back verification and tint quantization handling — the chain proven by
mw_block_place_blocks. Optional params.native=True switches to the C++ slot-85 fast path
(native_bridge.block_write), whose obj-pointer semantics are NOT yet calibrated
(RTTI guard rejects 'World' name string with not_instance) — that path stays
router-inaccessible until calibrated.

Boundary: mutates world blocks - confirm required. Integer block coords (x east, y up, z south).
"""
from __future__ import annotations

import json
import time
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "block_write_batch",
    "intent_tags": ["block_write", "block_build", "place_batch"],
    "intent": "Place/replace a batch of blocks at integer block coordinates with read-back verification.",
    "intent_zh": "批量放置/替换方块（整数格坐标，回读校验；染色量化由引擎处理）",
    "capability_boundary": (
        "Mutates world blocks - confirm required. Primary path = verified stdlib block service. "
        "C++ slot-85 direct write requires params.native=True and is NOT calibrated "
        "(RTTI not_instance on name string) - recipe refuses it until calibrated."
    ),
    "preconditions": {"bridge_online": True},
    "postconditions": {"written": True},
    "version_probe": "probe_v0",
    "verified": ["mw_block_place_blocks stdlib chain", "stdlib block_apply read-back verify"],
    "confirm_required": True,
}


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """L0: bridge reachable + Block service present in the live Lua state."""
    from minworld_mcp import native_bridge
    h = native_bridge.health(timeout=2.0)
    if not h.get("reachable"):
        return {"ok": False, "status": "bridge_offline", "reason": "bridge not reachable"}
    r = native_bridge.lua(
        "local B=package.loaded['luascript.ugc.framework.services.Block']; "
        "return JSON:encode({svc=type(B), get=type(B and B.GetBlockID)})",
        timeout_ms=5000, http_timeout=3.0)
    if not r.get("ok"):
        return {"ok": False, "status": "version_drift", "reason": str(r.get("error"))[:160]}
    val = json.loads((r.get("results") or ["{}"])[0])
    ok = val.get("svc") == "table" and val.get("get") == "function"
    return {"ok": ok, "status": "verified" if ok else "version_drift", "detail": val}


def run(params: dict[str, Any]) -> dict[str, Any]:
    from minworld_mcp.native_ops import dispatch
    t0 = time.monotonic()
    blocks = params.get("blocks") or params.get("items")
    if not blocks or not isinstance(blocks, (list, tuple)):
        return {"status": "precondition_failed", "recipe_id": RECIPE["id"],
                "escalate": {"level": "precondition_failed",
                             "reason": "blocks required: list of {x,y,z,blockid?,face?,color?}"},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    if params.get("native"):
        return {"status": "precondition_failed", "recipe_id": RECIPE["id"],
                "escalate": {"level": "capability_gap",
                             "reason": ("native slot-85 path not calibrated (RTTI not_instance on name string); "
                                        "use stdlib path (default) or calibrate obj-pointer semantics first"),
                             "context_pack": ["registry §3 slot 85", "slot_semantics.json"]}}
    res = dispatch("place_batch", {
        "blocks": list(blocks),
        "blockid": params.get("blockid", 605),
        "face": params.get("face", 0),
        "color": params.get("color"),
        "mode": params.get("mode", "place"),
        "verify": params.get("verify", True),
    }, timeout_ms=int(params.get("timeout_ms", 30000)))
    ok = bool(res.get("success")) and (res.get("failed", 0) in (0, None))
    out = {
        "status": "completed" if ok else "partial",
        "recipe_id": RECIPE["id"],
        "steps": [{"step": "place_batch", "ok": bool(res.get("success")),
                   "detail": {k: res.get(k) for k in ("done", "failed", "verified", "mismatch", "first_error") if k in res}}],
        "verify": {"postconditions": RECIPE["postconditions"]} if ok else None,
        "outputs": {"requested": len(blocks), "via": "stdlib block service (read-back verified)"},
        "elapsed_ms": round((time.monotonic() - t0) * 1000),
    }
    if not ok:
        out["escalate"] = {"level": "failed",
                           "reason": str(res.get("first_error") or res.get("error") or "block apply incomplete")[:200],
                           "context_pack": ["stdlib block_apply", "native_stdlib.lua"]}
    return out
