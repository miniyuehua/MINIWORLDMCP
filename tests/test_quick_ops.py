"""Tests for agent quick-call optimizations: content-hash registry, model_quick,
scene_commit, session handle cache and next-step hints."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from minworld_mcp import asset_registry, importer, quick_ops, server, session_cache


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
    # 打包变体不同 -> 独立条目，避免旧 ID 被误用
    assert asset_registry.lookup(src, target_height=4.0) is None
    # 内容变化 -> 独立条目
    other = _source(tmp_path, "hero2.glb", b"GLB-CONTENT-NEW")
    assert asset_registry.lookup(other) is None
    assert len(asset_registry.entries()) == 1
    assert asset_registry.forget(src) is True
    assert asset_registry.lookup(src) is None


def test_record_import_result_prefers_applied_model(tmp_path):
    src = _source(tmp_path)
    rec = asset_registry.record_import_result(
        src, {"ok": True, "model_str_used": "UGCObj_999", "model_str_candidates": ["UGCObj_000"]},
        import_file="pkg.zip",
    )
    assert rec["model_str"] == "UGCObj_999" and rec["confidence"] == "applied"
    assert asset_registry.record_import_result(src, {"ok": True}) is None
    # 未验证的候选串（可能来自上一次导入的残留）绝不能写进登记表
    poisoned = asset_registry.record_import_result(
        src, {"ok": True, "model_str_candidates": ["UGCOmod_s_601249875678605317"]},
        import_file="lantern.obj",
    )
    assert poisoned is None
    # 失败结果即便带 imported_model / used 也不登记
    assert asset_registry.record_import_result(
        src, {"ok": False, "model_str_used": "UGCObj_bad",
              "imported_model": {"id": "importmodel_s_1"}}) is None
    assert asset_registry.lookup(src)["model_str"] == "UGCObj_999"


def test_record_import_result_captures_freshly_imported_id(tmp_path):
    """确认「导入设置」后从游戏 Lua 清单里新出现的 id 才可作为 imported 证据登记。"""
    src = _source(tmp_path, "lantern.obj", b"OBJ-LANTERN")
    rec = asset_registry.record_import_result(
        src, {"ok": True, "imported_model": {"id": "importmodel_s_4242", "resId": "s_4242"},
              "resource_id": "s_4242", "model_str_candidates": ["importmodel_s_4242", "UGCOmod_s_4242"]},
        import_file="lantern.obj",
    )
    assert rec["model_str"] == "importmodel_s_4242"
    assert rec["asset_id"] == "s_4242"
    assert rec["confidence"] == "imported"
    assert rec["import_file"] == "lantern.obj"


def test_run_full_import_hash_fast_path(tmp_path, monkeypatch):
    """命中登记表时跳过打包 / FGUI / 文件框 / 固定 sleep。"""
    src = _source(tmp_path)
    asset_registry.register(src, model_str="UGCObj_777", confidence="applied")
    calls = []
    monkeypatch.setattr(importer, "prepare_model_package", lambda *a, **kw: pytest.fail("should not repackage"))
    monkeypatch.setattr(importer, "_finish_ui_import_steps", lambda *a, **kw: pytest.fail("should not run UI steps"))

    class Adapter:
        def call(self, action, params=None, timeout=None):
            calls.append((action, params))
            return {"success": True, "model_str": params["candidates"][0]}

    monkeypatch.setattr(importer, "NativeBridgeAdapter", Adapter)
    r = importer.run_full_import(str(src), apply_after=True)
    assert r["ok"] is True and r["registry_hit"] is True and r["model_str_used"] == "UGCObj_777"
    assert calls == [("set_model", {"target": "host_player", "candidates": ["UGCObj_777"], "method": "auto"})]
    assert "elapsed_ms" in r


def test_model_quick_hit_and_stale_fallback(tmp_path, monkeypatch):
    src = _source(tmp_path)
    reg = asset_registry.register(src, model_str="UGCObj_stale")
    events = []

    class Adapter:
        def call(self, action, params=None, timeout=None):
            c = params["candidates"][0]
            events.append(c)
            return {"success": c != "UGCObj_stale", "model_str": c}

    monkeypatch.setattr(importer, "NativeBridgeAdapter", Adapter)
    # 完整导入兜底路径（不触 UI，直接返回新 ID）
    def fake_full(input_path="", model_str="", **kw):
        if input_path:
            asset_registry.register(src, model_str="UGCObj_fresh", confidence="applied")
            return {"ok": True, "model_str_used": "UGCObj_fresh", "elapsed_ms": 1.0}
        return importer.run_full_import(input_path="", model_str=model_str, **kw)

    monkeypatch.setattr(quick_ops, "run_full_import", fake_full)
    r = quick_ops.model_quick(input_path=str(src))
    assert r["ok"] is True and r["model_str_used"] == "UGCObj_fresh" and events == ["UGCObj_stale"]
    assert "registry_hit" not in r
    assert r["next"]
    assert asset_registry.lookup(key=reg["key"])["model_str"] == "UGCObj_fresh"  # 坏条目已被新 ID 替换


def test_model_quick_requires_input():
    r = quick_ops.model_quick()
    assert r["ok"] is False and r["error"]["code"] == "INVALID_PARAMS"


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
    assert r["next"]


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
    from minworld_mcp import native_bridge
    monkeypatch.setattr(native_bridge, "block_write",
                        lambda *a, **kw: {"ok": True, "done": 1, "elapsed_us": 10})
    res = server.mw_native_block_write(obj="0xe2fb1d60", items=[[1, 2, 3, 605, 0]], confirm=True)
    assert res.structuredContent["next"] and "mw_native_objects" in res.structuredContent["next"][0]
