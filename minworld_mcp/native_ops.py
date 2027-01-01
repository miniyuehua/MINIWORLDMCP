"""High-level game operations executed through the injected native bridge.

These ops replace the legacy file-bridge transport for gameplay actions (player, blocks, models,
items, notify) and avoid depending on the private 7800 port for anything the game Lua API exposes.

The Lua implementations live in ``resources/native_stdlib.lua`` and are deployed once per game
Lua state into an isolated registry-backed session (never into ``_G``), so they do not leak into
map save data. Each Python call is one short ``POST /lua`` with a guard prefix that returns
``__MW_LIB_MISSING__`` when the game Lua state was recreated (e.g. map reload), triggering an
automatic redeploy + retry.
"""
from __future__ import annotations

import itertools
import re
import threading
import time
import uuid
from typing import Any

from . import native_bridge
from .config import RESOURCE_DIR

STDLIB_PATH = RESOURCE_DIR / "native_stdlib.lua"
SESSION = "__mw"
MISSING_MARK = "__MW_LIB_MISSING__"
MAX_BLOCKS = 200000
DEFAULT_BATCH = 200

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_DEPLOY_LOCK = threading.Lock()
_deployed: dict[str, Any] = {"version": None}


class NativeBridgeUnavailable(RuntimeError):
    """Native bridge is unreachable or has not captured a game lua_State yet."""


class NativeBridgeAdapter:
    """Adapter exposing the legacy ``bridge.call(action, params, timeout)`` / ``bridge.status()`` shape.

    Retained for internal callers that expect ``bridge.call(action, params, timeout)`` semantics;
    ops execute via ``native_stdlib`` in the game process (legacy ``fgui_client``/``importer`` were removed).
    """

    def status(self) -> dict[str, Any]:
        ok = available()
        return {"online": ok, "via": "native_bridge"}

    def call(self, action: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        params = dict(params or {})
        if action == "ui_shot":
            # Engine Snapshot writes into sandbox-only paths; Win32 client capture is exact and DPI-aware.
            return {"success": False, "fallback": "win32_client"}
        timeout_ms = max(1000, int(float(timeout or 10.0) * 1000))
        try:
            res = dispatch(action, params, timeout_ms=timeout_ms)
        except NativeBridgeUnavailable as e:
            return {"success": False, "ok": False, "error": str(e), "via": "native_bridge"}
        res.setdefault("success", bool(res.get("ok", False)))
        return res


# ---------------------------------------------------------------------------- stdlib deployment
def stdlib_source() -> str:
    return STDLIB_PATH.read_text(encoding="utf-8")


def stdlib_version() -> str:
    m = re.search(r'^M\.version\s*=\s*"([^"]+)"', stdlib_source(), re.M)
    if not m:
        raise RuntimeError("native_stdlib.lua is missing M.version")
    return m.group(1)


def _require_lua_state(auto: bool = True) -> dict[str, Any]:
    h = native_bridge.health(timeout=1.0)
    if not h.get("reachable") and auto:
        # The bridge is down (e.g. game restarted): let native_bridge auto-inject when the
        # elevated helper is alive, then re-probe. Throttled inside auto_inject.
        if native_bridge.auto_inject(reason="native_ops").get("ok"):
            h = native_bridge.health(timeout=1.0)
    if not h.get("reachable"):
        raise NativeBridgeUnavailable(str(h.get("error") or "native bridge not reachable"))
    if not h.get("lua_state"):
        raise NativeBridgeUnavailable("native bridge has not captured the game lua state yet")
    return h


def available() -> bool:
    try:
        _require_lua_state(auto=False)
        return True
    except NativeBridgeUnavailable:
        return False


def ensure_stdlib(force: bool = False) -> dict[str, Any]:
    """Deploy the bundled Lua helper library into the bridge's isolated session."""
    global _deployed
    ver = stdlib_version()
    _require_lua_state()
    if not force and _deployed.get("version") == ver:
        return {"ok": True, "version": ver, "deployed": False, "cached": True}
    with _DEPLOY_LOCK:
        if not force and _deployed.get("version") == ver:
            return {"ok": True, "version": ver, "deployed": False, "cached": True}
        res = native_bridge.lua(stdlib_source(), timeout_ms=15000, session=SESSION)
        if not res.get("ok"):
            raise NativeBridgeUnavailable(f"native stdlib deploy failed: {res.get('error') or res}")
        _deployed["version"] = ver
        return {"ok": True, "version": ver, "deployed": True, "results": res.get("results")}


def reset_stdlib_cache() -> None:
    """Forget the cached deployment (useful after session reset or in tests)."""
    _deployed["version"] = None


# ---------------------------------------------------------------------------- lua literal encoding
def _lua_str(s: str) -> str:
    out = s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t").replace("\0", "")
    return '"' + out + '"'


def _lua_literal(v: Any) -> str:
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "nil"
        return repr(v)
    if isinstance(v, str):
        return _lua_str(v)
    if isinstance(v, (list, tuple)):
        return "{" + ",".join(_lua_literal(x) for x in v) + "}"
    if isinstance(v, dict):
        parts = []
        for k, val in v.items():
            if isinstance(k, int):
                parts.append(f"[{k}]={_lua_literal(val)}")
            else:
                parts.append(f"[{_lua_str(str(k))}]={_lua_literal(val)}")
        return "{" + ",".join(parts) + "}"
    return _lua_str(str(v))


# ---------------------------------------------------------------------------- dispatch
def _is_op_error(res: dict[str, Any]) -> bool:
    """True when an op failed as a whole (no per-cell summary table was produced)."""
    return bool(res.get("error")) and res.get("done") is None and res.get("failed") is None


def dispatch(op: str, params: dict[str, Any] | None = None, timeout_ms: int = 5000) -> dict[str, Any]:
    """Run one stdlib op in the bridge session. Raises NativeBridgeUnavailable when the bridge is down."""
    _require_lua_state()
    ver = stdlib_version()
    lit = _lua_literal(params or {})
    code = (
        f'if type(__MW) ~= "table" or __MW.version ~= {_lua_str(ver)} then return "{MISSING_MARK}" end\n'
        f'return __MW.dispatch({_lua_str(op)}, {lit})'
    )
    nowindow_healed = False
    for _ in range(2):
        res = native_bridge.lua(code, timeout_ms=timeout_ms, session=SESSION)
        stage = res.get("stage")
        if stage in ("transport", "state"):
            raise NativeBridgeUnavailable(str(res.get("error") or f"native op {op} unavailable ({stage})"))
        if stage == "nowindow" and not nowindow_healed:
            # 2027-01-02 根因：窗口最小化时 GetWindowRect 面积 <200x200，桥的窗口枚举
            # 拒绝之 → UI 线程编组无窗口可用，所有 player 等 op 报 nowindow。
            # 自愈：还原窗口后重试一次（只试一次，绝不无限重试拖死决策层）。
            nowindow_healed = True
            try:
                from . import launcher
                launcher.restore_game_window()
                time.sleep(0.6)
                continue
            except Exception:
                pass
        results = res.get("results") or []
        if res.get("ok") and results and results[0] == MISSING_MARK:
            ensure_stdlib(force=True)
            continue
        if not res.get("ok"):
            return {"ok": False, "success": False, "error": str(res.get("error") or "native op failed"),
                    "stage": stage or "runtime", "via": "native_bridge"}
        val = results[0] if results else None
        out = dict(val) if isinstance(val, dict) else {"result": val}
        out.setdefault("ok", bool(out.get("success", True)))
        out["via"] = "native_bridge"
        return out
    return {"ok": False, "success": False, "error": f"native stdlib {ver} unavailable after redeploy", "via": "native_bridge"}


# ---------------------------------------------------------------------------- block job (chunked)
def place_blocks(blocks: list[dict[str, Any]] | None = None, box: dict[str, int] | None = None,
                 blockid: int | str = 605, color: int | None = None, face: int = 0,
                 batch_per_tick: int = DEFAULT_BATCH, world_id: int | None = None,
                 verify: bool = True, mode: str = "place") -> dict[str, Any]:
    """Place blocks in chunks (one bridge round trip per chunk) and track progress as a job.

    ``mode``: ``place`` (PlaceBlock) or ``replace`` (ReplaceBlock). ``verify`` reads each written
    cell back with ``GetBlockID`` and reports ``verified`` / ``mismatch`` counts.
    """
    _require_lua_state()
    items: list[dict[str, Any]] = []
    if blocks:
        for b in blocks:
            if isinstance(b, dict) and all(k in b for k in ("x", "y", "z")):
                items.append({
                    "x": int(b["x"]), "y": int(b["y"]), "z": int(b["z"]),
                    "blockid": b.get("blockid", b.get("id", blockid)),
                    "color": b.get("color", color), "face": b.get("face", face),
                })
        requested_total = len(items)
    elif box:
        x1, x2 = sorted((int(box["x1"]), int(box["x2"])))
        y1, y2 = sorted((int(box["y1"]), int(box["y2"])))
        z1, z2 = sorted((int(box["z1"]), int(box["z2"])))
        b_block = box.get("blockid", blockid)
        b_color = box.get("color", color)
        b_face = box.get("face", face)
        gen = ({"x": x, "y": y, "z": z, "blockid": b_block, "color": b_color, "face": b_face}
               for x in range(x1, x2 + 1) for y in range(y1, y2 + 1) for z in range(z1, z2 + 1))
        items = list(itertools.islice(gen, MAX_BLOCKS))
        requested_total = (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1)
    else:
        requested_total = len(items)
    if not items:
        return {"ok": False, "success": False, "error": "empty blocks"}

    job_id = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
    job: dict[str, Any] = {
        "job_id": job_id, "total": len(items), "requested_total": requested_total,
        "truncated": requested_total > len(items), "done": 0, "failed": 0,
        "verified": 0, "mismatch": 0, "recolored": 0, "finished": False, "first_error": None,
        "created_ts": round(time.time(), 3),
    }
    mismatches: list[Any] = []
    with _JOB_LOCK:
        _JOBS[job_id] = job
        if len(_JOBS) > 64:
            for old in sorted(_JOBS, key=lambda k: _JOBS[k]["created_ts"])[:-64]:
                _JOBS.pop(old, None)

    chunk = max(20, min(int(batch_per_tick or DEFAULT_BATCH), 500))
    first_error: str | None = None
    try:
        for i in range(0, len(items), chunk):
            part = items[i:i + chunk]
            res = dispatch("place_batch", {
                "blocks": part, "blockid": blockid, "face": face,
                "color": color if color is not None else -1, "world_id": world_id,
                "verify": bool(verify), "mode": mode or "place",
            }, timeout_ms=8000)
            if _is_op_error(res):
                # Op-level failure (bridge/transport/Lua error or missing Block service) means no
                # cell in this chunk was processed; per-cell counts below are only valid when the
                # stdlib returned a summary table.
                job["failed"] += len(part)
                if first_error is None:
                    first_error = str(res.get("error") or "place failed")
            else:
                job["done"] += int(res.get("done", len(part)) or 0)
                job["failed"] += int(res.get("failed", 0) or 0)
                job["verified"] = int(job.get("verified", 0) or 0) + int(res.get("verified", 0) or 0)
                job["mismatch"] = int(job.get("mismatch", 0) or 0) + int(res.get("mismatch", 0) or 0)
                job["recolored"] = int(job.get("recolored", 0) or 0) + int(res.get("recolored", 0) or 0)
                if isinstance(res.get("mismatches"), list) and len(mismatches) < 8:
                    mismatches.extend(res["mismatches"][:8 - len(mismatches)])
                if first_error is None and res.get("first_error"):
                    first_error = str(res.get("first_error"))
            job["first_error"] = first_error
            if i + chunk < len(items):
                time.sleep(0.016)
    finally:
        job["finished"] = True
        job["elapsed_s"] = round(time.time() - job["created_ts"], 3)
    ok = job["failed"] == 0 and job["mismatch"] == 0
    out: dict[str, Any] = {
        "ok": ok, "success": ok, "job_id": job_id,
        **{k: job[k] for k in ("total", "requested_total", "truncated", "done", "failed", "verified", "mismatch", "recolored", "finished", "first_error")},
    }
    if mismatches:
        out["mismatches"] = mismatches[:8]
    return out


def block_get(x: int, y: int, z: int) -> dict[str, Any]:
    """Read one block cell at integer block coordinates (x east+/west-, y up+, z south+/north-)."""
    return dispatch("block_get", {"x": int(x), "y": int(y), "z": int(z)}, timeout_ms=5000)


def block_remove(blocks: list[dict[str, Any]] | None = None, box: dict[str, int] | None = None,
                 drop: bool = False, verify: bool = True, world_id: int | None = None,
                 batch_size: int = 200) -> dict[str, Any]:
    """Destroy blocks in chunks via the official UGC DestroyBlock service, with GetBlockID read-back."""
    _require_lua_state()
    items: list[dict[str, Any]] = []
    if blocks:
        for b in blocks:
            if isinstance(b, dict) and all(k in b for k in ("x", "y", "z")):
                items.append({"x": int(b["x"]), "y": int(b["y"]), "z": int(b["z"])})
        requested_total = len(items)
    elif box:
        x1, x2 = sorted((int(box["x1"]), int(box["x2"])))
        y1, y2 = sorted((int(box["y1"]), int(box["y2"])))
        z1, z2 = sorted((int(box["z1"]), int(box["z2"])))
        gen = ({"x": x, "y": y, "z": z} for x in range(x1, x2 + 1) for y in range(y1, y2 + 1) for z in range(z1, z2 + 1))
        items = list(itertools.islice(gen, MAX_BLOCKS))
        requested_total = (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1)
    else:
        requested_total = len(items)
    if not items:
        return {"ok": False, "success": False, "error": "empty blocks"}
    done = failed = verified = mismatch = 0
    first_error: str | None = None
    mismatches: list[Any] = []
    step = max(1, min(int(batch_size or 200), 400))
    for i in range(0, len(items), step):
        part = items[i:i + step]
        res = dispatch("block_remove", {
            "blocks": part, "drop": bool(drop), "verify": bool(verify), "world_id": world_id,
        }, timeout_ms=10000)
        if _is_op_error(res) or (res.get("failed") is None and res.get("done") is None):
            failed += len(part)
            if first_error is None:
                first_error = str(res.get("error") or res.get("first_error") or "destroy failed")
        else:
            done += int(res.get("done", 0) or 0)
            failed += int(res.get("failed", 0) or 0)
            verified += int(res.get("verified", 0) or 0)
            mismatch += int(res.get("mismatch", 0) or 0)
            if isinstance(res.get("mismatches"), list) and len(mismatches) < 8:
                mismatches.extend(res["mismatches"][:8 - len(mismatches)])
            if first_error is None and res.get("first_error"):
                first_error = str(res.get("first_error"))
    ok = failed == 0 and mismatch == 0
    out: dict[str, Any] = {
        "ok": ok, "success": ok, "total": len(items), "requested_total": requested_total,
        "truncated": requested_total > len(items), "done": done, "failed": failed,
        "verified": verified, "mismatch": mismatch, "first_error": first_error,
    }
    if mismatches:
        out["mismatches"] = mismatches[:8]
    return out


def job_status(job_id: str) -> dict[str, Any]:
    with _JOB_LOCK:
        job = _JOBS.get(str(job_id))
        if not job:
            return {"ok": True, "found": False, "job_id": str(job_id)}
        return {"ok": True, "found": True, **dict(job)}
