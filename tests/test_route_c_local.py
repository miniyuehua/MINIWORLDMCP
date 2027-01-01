"""Offline unit tests for Route C pure-API local import module (no live game required)."""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from minworld_mcp import route_c_local


@pytest.fixture()
def sample_obj(tmp_path: Path) -> Path:
    p = tmp_path / "crate_box.obj"
    p.write_text(
        "# test\nmtllib crate.mtl\no crate\n"
        "v -0.8 0 0.8\nv 0.8 0 0.8\nv 0.8 2 0.8\nv -0.8 2 0.8\n"
        "vt 0 1\nvt 1 1\nvt 1 0\nvt 0 0\nvn 0 0 1\n"
        "usemtl crate_mat\nf 1/1/1 2/2/1 3/3/1 4/4/1\n",
        encoding="utf-8",
    )
    (tmp_path / "crate_box.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    )
    return p


def test_build_body_obj_bytes_normalizes_names_and_material(sample_obj: Path) -> None:
    b = route_c_local.build_body_obj_bytes(sample_obj)
    text = b.decode("utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    assert "mtllib crate.mtl" not in text
    assert "o body" in lines
    assert "usemtl body" in lines
    # usemtl must appear before first face line (proven layout that binds body.png)
    assert lines.index("usemtl body") < next(i for i, l in enumerate(lines) if l.startswith("f "))


def test_write_staging_zip_layout(sample_obj: Path, tmp_path: Path) -> None:
    b = route_c_local.build_body_obj_bytes(sample_obj)
    zp = tmp_path / "stage" / "s_test.uasset"
    info = route_c_local.write_staging_zip(b, sample_obj.with_suffix(".png"), zp)
    assert zp.exists() and info["size"] > 0
    with zipfile.ZipFile(zp) as z:
        assert sorted(z.namelist()) == ["body.obj", "body.png"]
        assert z.getinfo("body.obj").flag_bits & 0x1 == 0  # staging zip is plain, EncryptFile encrypts later
        assert z.read("body.obj").startswith(b"v ") is False or b"v -0.8" in z.read("body.obj")


def test_inspect_encrypted_uasset_missing_file(tmp_path: Path) -> None:
    out = route_c_local.inspect_encrypted_uasset(tmp_path / "nope.uasset")
    assert out["ok"] is False and "not found" in out["error"]


def test_remove_local_resource_requires_confirm() -> None:
    out = route_c_local.remove_local_resource("s_123", confirm=False)
    assert out["ok"] is False and "confirm" in out["error"]


def test_remove_local_resource_rejects_bad_id_chars() -> None:
    with pytest.raises(ValueError):
        route_c_local.remove_local_resource("../evil", confirm=True)


def test_model_quick_prefer_local_api_miss_then_cache_hit(tmp_path, monkeypatch) -> None:
    from minworld_mcp import asset_registry, quick_ops

    monkeypatch.setenv("MW_ASSET_REGISTRY", str(tmp_path / "asset_registry.json"))
    src = tmp_path / "crate.obj"
    src.write_bytes(b"o crate\nv 0 0 0\n")

    calls = {"import": 0, "mount": 0}

    def fake_import(input_path, **kw):
        calls["import"] += 1
        # mimic real module registration into asset_registry
        asset_registry.register(
            input_path, model_str="UGCObj_s_test_rc1", asset_id="s_test_rc1",
            package_format="auto", target_height=kw.get("target_height", 2.0), flip_z=kw.get("flip_z", False),
            confidence="verified_geometry",
            extra={"channel": "route_c_local_api"},
        )
        return {"ok": True, "model_str": "UGCObj_s_test_rc1", "logic_id": "s_test_rc1", "channel": "route_c_local_api"}

    def fake_mount(model_str, target="host_player", restore_after=False, **kw):
        calls["mount"] += 1
        return {"verified": True, "final_stat": {"submesh": 1, "matcount": 1, "finished": True}}

    monkeypatch.setattr(quick_ops.route_c_local, "import_obj_local", fake_import)
    monkeypatch.setattr(quick_ops.route_c_local, "mount_and_verify", fake_mount)
    # Ensure run_full_import (UI path) is never touched
    monkeypatch.setattr(quick_ops, "run_full_import", lambda *a, **k: (_ for _ in ()).throw(AssertionError("UI path used!")))

    r1 = quick_ops.model_quick(input_path=str(src), prefer_local_api=True)
    assert r1["ok"] is True and r1["model_str_used"] == "UGCObj_s_test_rc1" and calls["import"] == 1

    r2 = quick_ops.model_quick(input_path=str(src), prefer_local_api=True)
    assert r2["ok"] is True and r2.get("registry_hit") is True and r2.get("channel") == "route_c_local_api"
    assert calls["import"] == 1 and calls["mount"] == 1
