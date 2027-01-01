"""Session-scoped handle cache for agent quick calls.

Heap scanning for ``World`` (default 4096 MB) costs hundreds of milliseconds and
slot_policy self-checks hit RTTI twice; caching them per game process (keyed by
bridge pid + lua_state + version) removes that overhead from every build step.
Game restart / map reload changes the signature and invalidates automatically.
"""
from __future__ import annotations

import threading
from typing import Any

from . import native_bridge, slot_policy

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"sig": None, "world": None, "policy": None, "hits": 0, "scans": 0}


def signature(health: dict[str, Any] | None = None) -> str:
    h = health if health is not None else native_bridge.health(timeout=1.5)
    return f"{h.get('pid')}|{h.get('lua_state')}|{h.get('version')}"


def world_instance(refresh: bool = False, scan_mb: int = 2048,
                   max_results: int = 10) -> dict[str, Any]:
    """Return the cached World main-vtable instance address and module_base."""
    sig = signature()
    with _LOCK:
        if not refresh and _STATE["sig"] == sig and _STATE["world"]:
            _STATE["hits"] += 1
            out = dict(_STATE["world"])
            out["cached"] = True
            return out
    r = native_bridge.objects(name="World", max_results=max_results, scan_mb=scan_mb, timeout=90.0)
    if not r.get("ok") or not r.get("instances"):
        return {"ok": False, "error": r.get("error") or "no_world_instance", "elapsed_ms": r.get("elapsed_ms")}
    inst = r["instances"][0]
    addr = inst["addr"] if isinstance(inst, dict) else str(inst)
    out = {"ok": True, "obj": addr, "module_base": r.get("module_base", ""),
           "elapsed_ms": r.get("elapsed_ms"), "cached": False}
    with _LOCK:
        _STATE["sig"] = sig
        _STATE["world"] = out
        _STATE["scans"] += 1
    return dict(out)


def policy_check(refresh: bool = False) -> dict[str, Any]:
    """Cached slot_policy self-check, invalidated on process/bridge version change."""
    sig = signature()
    with _LOCK:
        if not refresh and _STATE["sig"] == sig and _STATE["policy"]:
            return dict(_STATE["policy"])
    res = slot_policy.check()
    with _LOCK:
        _STATE["sig"] = sig
        _STATE["policy"] = res
    return dict(res)


def invalidate() -> None:
    with _LOCK:
        _STATE["sig"] = None
        _STATE["world"] = None
        _STATE["policy"] = None


def status() -> dict[str, Any]:
    with _LOCK:
        return {"sig": _STATE["sig"], "cached_world": bool(_STATE["world"]),
                "cached_policy": bool(_STATE["policy"]),
                "hits": _STATE["hits"], "scans": _STATE["scans"]}
