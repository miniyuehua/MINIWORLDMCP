"""Agent quick-call operations: one tool round trip per build task (pure API only).

- ``model_quick``: Route C pure-API import/mount with content-hash registry fast path.
  Never invokes FGUI clicks, file dialogs, or cloud upload (UI pipeline removed).
- ``scene_commit``: declarative transaction combining native C++ block batch write,
  model mounts and optional player teleport in a single call.
"""
from __future__ import annotations

import itertools
import time
from typing import Any

from . import asset_registry, native_bridge, native_ops, route_c_local, session_cache

MAX_BLOCKS_PER_REQUEST = 20000


def _next_hints(res: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    if res.get("model_str_used"):
        hints.append("mw_model_set(target='host_player', model='" + str(res["model_str_used"]) + "') 可复核当前挂载")
    if res.get("ok") and not res.get("registry_hit") and res.get("registry_key"):
        hints.append("已登记内容哈希，下次同一文件调用 mw_model_import 命中登记表将直接验证挂载")
    if res.get("blocks_done"):
        hints.append("用 mw_block_get 回读验证方块")
    return hints


def model_quick(
    input_path: str = "",
    model_str: str = "",
    asset_id: str = "",
    target: str = "host_player",
    apply: bool = True,
    package_format: str = "auto",
    target_height: float | None = 2.0,
    flip_z: bool = False,
    name: str = "",
    desc: str = "",
    file_type: int = 0,
    texture_path: str = "",
    restore_after: bool = False,
    verify_timeout: float = 8.0,
    expected_submesh: int = 0,
) -> dict[str, Any]:
    """Route C pure-API model import & geometry-verified mount with content-hash cache.

    - ``input_path``: ``.obj`` / ``.glb`` local source. Cache hit (verified_geometry,
      ``channel == route_c_local_api``) skips packaging and mounts via geometry check.
    - ``model_str`` / ``asset_id`` without ``input_path``: mount/verify an already-registered id.
    Always zero UI, zero cloud upload; never falls back to FGUI.
    """
    started = time.monotonic()
    via = "mw_model_import"
    if not (input_path or model_str or asset_id):
        return {"ok": False, "success": False, "error": {"code": "INVALID_PARAMS",
                "message": "需提供 input_path / model_str / asset_id 之一"}, "via": via}

    if not input_path:
        ms = model_str or f"UGCObj_{asset_id}"
        if not apply:
            return {"ok": True, "success": True, "model_str_used": ms, "model_str": ms,
                    "channel": "route_c_local_api", "via": via,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
        mnt = route_c_local.mount_and_verify(
            model_str=ms, target=target, restore_after=restore_after,
            expected_submesh=expected_submesh, verify_timeout=verify_timeout,
        )
        ok = bool(mnt.get("verified"))
        return {"ok": ok, "success": ok, "model_str_used": ms, "model_str": ms,
                "model_str_candidates": [ms], "mount": mnt,
                "channel": "route_c_local_api", "cloud_upload_called": False,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "via": via}

    try:
        hit = asset_registry.lookup(input_path, package_format, target_height, flip_z)
    except Exception:
        hit = None

    if hit and hit.get("model_str") and hit.get("channel") == "route_c_local_api":
        if not apply:
            return {
                "ok": True, "success": True, "model_str_used": hit["model_str"], "model_str": hit["model_str"],
                "registry_hit": True, "registry_key": hit["key"], "channel": "route_c_local_api",
                "cloud_upload_called": False,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "via": via,
            }
        mnt = route_c_local.mount_and_verify(
            model_str=hit["model_str"], target=target, restore_after=False,
            verify_timeout=verify_timeout,
        )
        if mnt.get("verified"):
            out = {
                "ok": True, "success": True, "model_str_used": hit["model_str"], "model_str": hit["model_str"],
                "model_str_candidates": [hit["model_str"]], "mount": mnt,
                "registry_hit": True, "registry_key": hit["key"],
                "channel": "route_c_local_api", "cloud_upload_called": False,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "via": via,
            }
            out["next"] = _next_hints(out)
            return out
        try:
            asset_registry.forget(key=hit["key"])
        except Exception:
            pass

    res = route_c_local.import_obj_local(
        input_path, name=name, desc=desc, file_type=file_type, apply=apply, target=target,
        restore_after=restore_after, texture_path=texture_path, expected_submesh=expected_submesh,
        verify_timeout=verify_timeout, flip_z=flip_z, target_height=target_height,
    )
    out = dict(res)
    ms = res.get("model_str") or ""
    ok = bool(res.get("ok"))
    out["success"] = ok
    out["model_str_used"] = ms
    out["model_str"] = ms
    out["model_str_candidates"] = [ms] if ms else []
    out["channel"] = res.get("channel") or "route_c_local_api"
    out["cloud_upload_called"] = False
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    out["via"] = via
    out["next"] = _next_hints(out)
    return out


def _expand_blocks(blocks: Any, box: dict[str, int] | None = None,
                   blockid: int | str = 605, color: int | None = None) -> list[Any]:
    """Normalize blocks / box into native_bridge.block_write items."""
    items: list[Any] = []
    if isinstance(blocks, list):
        items.extend(blocks)
    if box:
        x0, x1 = int(box["x0"]), int(box["x1"])
        y0, y1 = int(box["y0"]), int(box["y1"])
        z0, z1 = int(box["z0"]), int(box["z1"])
        bid = int(box.get("blockid", blockid))
        state = int(box.get("state", color or 0))
        for x, y, z in itertools.product(range(x0, x1 + 1), range(y0, y1 + 1), range(z0, z1 + 1)):
            items.append({"x": x, "y": y, "z": z, "blockid": bid, "state": state})
    return items


def _resolve_world(obj: str = "") -> dict[str, Any]:
    if obj:
        return {"ok": True, "obj": obj}
    return session_cache.world_instance()


def scene_commit(
    blocks: list[Any] | None = None,
    box: dict[str, int] | None = None,
    blockid: int | str = 605,
    models: list[dict[str, Any]] | None = None,
    teleport: dict[str, Any] | None = None,
    obj: str = "",
    name: str = "World",
    slot: int = 85,
    src: int = 3,
    confirm: bool = False,
) -> dict[str, Any]:
    """Declarative single-call scene commit: native block batch + model mounts + teleport."""
    started = time.monotonic()
    if not confirm:
        return {"ok": False, "success": False, "error": {"code": "CONFIRM_REQUIRED",
                "message": "场景提交会修改地图，需 confirm=true"}, "via": "mw_scene_commit"}
    items = _expand_blocks(blocks, box, blockid)
    out: dict[str, Any] = {"ok": True, "success": True, "via": "mw_scene_commit", "stages": {}}

    if items:
        w = _resolve_world(obj)
        if not w.get("ok"):
            return {"ok": False, "success": False, "error": {"code": "NOT_FOUND",
                    "message": f"未找到 World 实例: {w.get('error')}"}, "via": "mw_scene_commit"}
        obj_addr = w["obj"]
        done = 0
        elapsed_us = 0
        for chunk_start in range(0, len(items), MAX_BLOCKS_PER_REQUEST):
            chunk = items[chunk_start:chunk_start + MAX_BLOCKS_PER_REQUEST]
            r = native_bridge.block_write(obj_addr, items=chunk, name=name, slot=slot, src=src)
            if not r.get("ok"):
                if r.get("error") in ("not_instance", "slot_out_of_range"):
                    w2 = session_cache.world_instance(refresh=True)
                    if w2.get("ok"):
                        r = native_bridge.block_write(w2["obj"], items=chunk, name=name, slot=slot, src=src)
                        obj_addr = w2["obj"]
                if not r.get("ok"):
                    out["ok"] = False
                    out["success"] = False
                    out["stages"]["blocks"] = r
                    out["error"] = {"code": "EXEC_FAILED", "message": f"批量写块失败: {r.get('error')}"}
                    break
            done += int(r.get("done", len(chunk)))
            elapsed_us += int(r.get("elapsed_us", 0))
        out["stages"]["blocks"] = {"done": done, "elapsed_us": elapsed_us, "obj": obj_addr,
                                   "cached_handle": bool(w.get("cached"))}
        out["blocks_done"] = done

    if out["ok"] and models:
        mres = []
        for spec in models:
            if not isinstance(spec, dict):
                mres.append({"ok": False, "error": "model spec must be an object"})
                continue
            m = model_quick(
                input_path=str(spec.get("input_path") or ""),
                model_str=str(spec.get("model_str") or ""),
                asset_id=str(spec.get("asset_id") or ""),
                target=str(spec.get("target") or "host_player"),
                target_height=spec.get("target_height", 2.0),
            )
            mres.append({"ok": bool(m.get("ok")), "model_str_used": m.get("model_str_used"),
                         "registry_hit": m.get("registry_hit", False), "elapsed_ms": m.get("elapsed_ms")})
        out["stages"]["models"] = mres
        if not all(x["ok"] for x in mres):
            out["ok"] = False
            out["success"] = False
            out["error"] = {"code": "EXEC_FAILED", "message": "部分模型挂载失败"}

    if out["ok"] and teleport:
        t = native_ops.dispatch("teleport", teleport, timeout_ms=5000)
        out["stages"]["teleport"] = t
        if not t.get("success", t.get("ok")):
            out["ok"] = False
            out["success"] = False
            out["error"] = {"code": "EXEC_FAILED", "message": f"teleport 失败: {t.get('error')}"}

    out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    out["next"] = _next_hints(out)
    return out
