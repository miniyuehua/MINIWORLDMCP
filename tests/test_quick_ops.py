"""Tests for pure-API quick operations: content-hash registry, route C model_quick,
scene_commit, session handle cache and next-step hints."""
from __future__ import annotations

from pathlib import Path

import pytest

from minworld_mcp import asset_registry, quick_ops, server, session_cache


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("MW_ASSET_REGISTRY", str(tmp_path / "asset_registry.json"))
    session_cache.invalidate()
    yield
    session_cache.invalidate()


def _source(tmp_path: Path, name: str = "hero.glb", data: bytes = b"GLB-CONTENT") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_registry_roundtrip_and_variant(tmp_path):
    src = _source(tmp_path)
    assert asset_registry.lookup(src) is None
    e = asset_registry.register(src, model_str="UGCObj_123", import_file="hero_import.zip")
    assert e["confidence"] == "applied" and len(e["sha256"]) == 64
    hit = asset_registry.lookup(src)
    assert hit["model_str"] == "UGCObj_123" and hit["key"] == e["key"]
    assert asset_registry.lookup(src, target_height=4.0) is None
    other = _source(tmp_path, "hero2.glb", b"GLB-CONTENT-NEW")
    assert asset_registry.lookup(other) is None
    assert len(asset_registry.entries()) == 1
    assert asset_registry.forget(src) is True
    assert asset_registry.lookup(src) is None


def test_model_quick_pure_route_c_miss_then_cache_hit(tmp_path, monkeypatch):
    src = _source(tmp_path, "crate.obj", b"o crate\nv 0 0 0\n")
    calls = {"import": 0, "mount": 0}

    def fake_import(input_path, **kw):
        calls["import"] += 1
        asset_registry.register(
            input_path, model_str="UGCObj_s_rc1", asset_id="s_rc1",
            package_format="auto", target_height=kw.get("target_height", 2.0), flip_z=kw.get("flip_z", False),
            confidence="verified_geometry", extra={"channel": "route_c_local_api"},
        )
        return {"ok": True, "model_str": "UGCObj_s_rc1", "logic_id": "s_rc1", "channel": "route_c_local_api"}

    def fake_mount(model_str, target="host_player", restore_after=False, **kw):
        calls["mount"] += 1
        return {"verified": True, "final_stat": {"submesh": 1, "matcount": 1, "finished": True}}

    monkeypatch.setattr(quick_ops.route_c_local, "import_obj_local", fake_import)
    monkeypatch.setattr(quick_ops.route_c_local, "mount_and_verify", fake_mount)

    r1 = quick_ops.model_quick(input_path=str(src))
    assert r1["ok"] is True and r1["model_str_used"] == "UGCObj_s_rc1" and calls["import"] == 1
    assert "run_full_import" not in r1 and r1["channel"] == "route_c_local_api"

    r2 = quick_ops.model_quick(input_path=str(src))
    assert r2["ok"] is True and r2.get("registry_hit") is True and calls["import"] == 1 and calls["mount"] == 1


def test_model_quick_mount_by_model_str_and_requires_input(monkeypatch):
    r = quick_ops.model_quick()
    assert r["ok"] is False and r["error"]["code"] == "INVALID_PARAMS"

    monkeypatch.setattr(quick_ops.route_c_local, "mount_and_verify",
                        lambda **kw: {"verified": True, "final_stat": {"submesh": 1}})
    out = quick_ops.model_quick(model_str="UGCObj_s_123")
    assert out["ok"] is True and out["model_str_used"] == "UGCObj_s_123"


def test_session_cache_invalidates_on_pid_change(monkeypatch):
    monkeypatch.setattr(session_cache, "signature", lambda health=None: "100|True|2.7.6")
    monkeypatch.setattr(session_cache.native_bridge, "objects",
                        lambda **kw: {"ok": True, "module_base": "0x180000000",
                                      "instances": [{"addr": "0xe2fb1d60"}], "elapsed_ms": 812.5})
    w1 = session_cache.world_instance()
    assert w1["ok"] and w1["obj"] == "0xe2fb1d60" and w1["cached"] is False
    w2 = session_cache.world_instance()
    assert w2["cached"] is True and session_cache.status()["hits"] == 1
    monkeypatch.setattr(session_cache, "signature", lambda health=None: "200|True|2.7.6")
    w3 = session_cache.world_instance()
    assert w3["cached"] is False and session_cache.status()["scans"] == 2


def test_scene_commit_blocks_models_teleport(monkeypatch):
    writes = []
    monkeypatch.setattr(session_cache, "world_instance",
                        lambda refresh=False: {"ok": True, "obj": "0xe2fb1d60", "cached": True})
    monkeypatch.setattr(quick_ops.native_bridge, "block_write",
                        lambda obj, items=None, **kw: (writes.append((obj, items)) or
                                                       {"ok": True, "done": len(items), "elapsed_us": 100}))
    monkeypatch.setattr(quick_ops, "model_quick",
                        lambda **kw: {"ok": True, "model_str_used": "UGCObj_1", "registry_hit": True})
    monkeypatch.setattr(quick_ops.native_ops, "dispatch",
                        lambda op, p, timeout_ms=5000: {"ok": True, "success": True, "method": "Actor:SetPosition"})

    no = quick_ops.scene_commit(blocks=[[10, 60, 8, 605, 0]])
    assert no["ok"] is False and no["error"]["code"] == "CONFIRM_REQUIRED"

    r = quick_ops.scene_commit(
        blocks=[[10, 60, 8, 605, 0]], box={"x0": 11, "x1": 12, "y0": 60, "y1": 60, "z0": 8, "z1": 8},
        models=[{"model_str": "UGCObj_1"}], teleport={"x": 10, "y": 61, "z": 8}, confirm=True,
    )
    assert r["ok"] is True and r["blocks_done"] == 3
    assert writes[0][0] == "0xe2fb1d60" and len(writes[0][1]) == 3
    assert r["stages"]["models"][0]["registry_hit"] is True
    assert r["stages"]["teleport"]["success"] is True


def test_scene_commit_refreshes_stale_world_handle(monkeypatch):
    calls = []
    def bw(obj, items=None, **kw):
        calls.append(obj)
        if len(calls) == 1:
            return {"ok": False, "error": "not_instance"}
        return {"ok": True, "done": len(items), "elapsed_us": 50}
    monkeypatch.setattr(session_cache, "world_instance",
                        lambda refresh=False: {"ok": True, "obj": "0xNEW" if refresh else "0xOLD", "cached": False})
    monkeypatch.setattr(quick_ops.native_bridge, "block_write", bw)
    r = quick_ops.scene_commit(blocks=[[1, 2, 3, 605, 0]], confirm=True)
    assert r["ok"] is True and calls == ["0xOLD", "0xNEW"]


def test_next_hints_injected_on_native_block_write(monkeypatch):
    monkeypatch.setattr(quick_ops.native_bridge, "block_write",
                        lambda *a, **kw: {"ok": True, "done": 1, "elapsed_us": 10})
    monkeypatch.setattr(session_cache, "world_instance",
                        lambda refresh=False: {"ok": True, "obj": "0xe2fb1d60", "cached": True})
    res = server.mw_native_block_write(obj="0xe2fb1d60", items=[[1, 2, 3, 605, 0]], confirm=True)
    hints = res.structuredContent.get("next") or []
    assert hints and "mw_block_get" in hints[0]
