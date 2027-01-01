"""Content-hash asset registry: source file SHA-256 -> imported model_str / asset_id.

Purpose: avoid repeating the expensive UI-driven import chain (package -> FGUI ->
file dialog -> fixed sleeps -> full disk scan -> candidate probing) for a model
whose bytes have already been imported into the game.

Key = sha256(source_bytes) + normalized packaging variant, so changing
target_height / flip_z / format produces a distinct entry instead of a stale ID.

Storage is ``runtime/asset_registry.json`` (or ``MW_ASSET_REGISTRY``); atomic
replace + lock keeps concurrent MCP tool calls safe.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR

_LOCK = threading.Lock()
REGISTRY_VERSION = 1


def registry_path() -> Path:
    env = os.environ.get("MW_ASSET_REGISTRY")
    return Path(env).expanduser().resolve() if env else RUNTIME_DIR / "asset_registry.json"


def _load_unlocked() -> dict[str, Any]:
    p = registry_path()
    if not p.exists():
        return {"version": REGISTRY_VERSION, "entries": {}}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("entries"), dict):
            return d
    except Exception:
        pass
    return {"version": REGISTRY_VERSION, "entries": {}}


def _save_unlocked(data: dict[str, Any]) -> None:
    p = registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_DIRECT_FORMAT_BY_EXT = {
    ".obj": "obj_direct",
    ".glb": "glb_direct",
    ".fbx": "fbx_direct",
    ".bbmodel": "bbmodel_direct",
}


def normalize_format(path: str | Path, package_format: str = "auto") -> str:
    """导入方式标识：游戏文件框直接吃 .obj/.glb/.fbx/.bbmodel，不再有 zip 打包变体。"""
    if package_format != "auto":
        return package_format
    return _DIRECT_FORMAT_BY_EXT.get(Path(path).suffix.lower(), "raw")


def variant_key(package_format: str = "auto", target_height: float | None = 2.0,
                flip_z: bool = False) -> str:
    h = "None" if target_height is None else str(float(target_height))
    return f"{package_format}|{h}|{bool(flip_z)}"


def make_key(sha: str, variant: str) -> str:
    return f"{sha}:{variant}"


def lookup(path: str | Path | None = None, package_format: str = "auto",
           target_height: float | None = 2.0, flip_z: bool = False,
           sha: str | None = None, key: str | None = None) -> dict[str, Any] | None:
    """Return the cached import record for a source file/hash, or None."""
    if key:
        k = key
    else:
        h = sha or (file_sha256(path) if path else "")
        if not h:
            return None
        fmt = normalize_format(path or "", package_format)
        k = make_key(h, variant_key(fmt, target_height, flip_z))
    with _LOCK:
        entry = _load_unlocked()["entries"].get(k)
    return dict(entry) if isinstance(entry, dict) else None


def register(path: str | Path | None = None, *, model_str: str = "", asset_id: str = "",
             import_file: str = "", package_format: str = "auto",
             target_height: float | None = 2.0, flip_z: bool = False,
             sha: str | None = None, confidence: str = "applied",
             extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Upsert one content-hash record. Only call with an actually applied/verified ID."""
    h = sha or (file_sha256(path) if path else "")
    if not h:
        raise ValueError("register requires a source path or sha")
    fmt = normalize_format(path or "", package_format)
    k = make_key(h, variant_key(fmt, target_height, flip_z))
    entry = {
        "key": k,
        "sha256": h,
        "variant": variant_key(fmt, target_height, flip_z),
        "source_path": str(Path(path).resolve()) if path else "",
        "import_file": import_file,
        "model_str": model_str,
        "asset_id": asset_id,
        "confidence": confidence,
        "imported_at": round(time.time(), 3),
    }
    if extra:
        entry.update(extra)
    with _LOCK:
        data = _load_unlocked()
        data["entries"][k] = entry
        _save_unlocked(data)
    return entry


def forget(path: str | Path | None = None, *, key: str | None = None,
           package_format: str = "auto", target_height: float | None = 2.0,
           flip_z: bool = False) -> bool:
    """Drop a stale entry (e.g. after a cached modelStr fails to mount)."""
    if key:
        k = key
    else:
        h = file_sha256(path) if path else ""
        if not h:
            return False
        k = make_key(h, variant_key(normalize_format(path or "", package_format), target_height, flip_z))
    with _LOCK:
        data = _load_unlocked()
        if k not in data["entries"]:
            return False
        del data["entries"][k]
        _save_unlocked(data)
    return True


def entries() -> list[dict[str, Any]]:
    with _LOCK:
        return list(_load_unlocked()["entries"].values())


def record_import_result(input_path: str | Path, result: dict[str, Any], *,
                         package_format: str = "auto", target_height: float | None = 2.0,
                         flip_z: bool = False, import_file: str = "") -> dict[str, Any] | None:
    """Register the resolved ID produced by ``run_full_import`` only when verified.

    Only two sources count (never the raw ``model_str_candidates`` list — that list may
    contain guesses from previous imports and poisoned the registry before):

    * ``model_str_used``  — the game accepted the ID in ``set_model`` (confidence=applied)
    * ``imported_model``  — ID freshly captured by diffing the in-game resource list
      after confirming 「导入设置」 (confidence=imported)
    """
    if not result.get("ok"):
        return None
    used = str(result.get("model_str_used") or "")
    imported = result.get("imported_model")
    imported_id = str(imported.get("id") or "") if isinstance(imported, dict) else ""
    imported_res = str(result.get("resource_id") or "") if isinstance(imported, dict) else ""
    asset_ids = [str(a) for a in (result.get("asset_id_candidates") or []) if a]

    if used:
        model_str, asset_id = used, (asset_ids[0] if asset_ids else imported_res)
        confidence = "applied"
    elif imported_id:
        model_str, asset_id = imported_id, imported_res
        confidence = "imported"
    else:
        return None
    return register(input_path, model_str=model_str, asset_id=asset_id,
                    import_file=import_file, package_format=package_format,
                    target_height=target_height, flip_z=flip_z, confidence=confidence)
