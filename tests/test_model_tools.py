"""Tests for GLB conversion, direct model import resolution, and candidate string helpers."""
from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import pytest

from PIL import Image

from minworld_mcp.model_tools import candidate_model_strings, glb_to_obj_and_png, prepare_model_package


def make_synthetic_glb(path: Path, height: float = 0.5) -> None:
    # 四边形两个三角形，高度 0.5，用于验证 target_height 缩放与 y=0 落地
    positions = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, height, 0.0), (0.0, height, 0.0)]
    uvs = [(0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (0.0, 0.0)]
    indices = [0, 1, 2, 0, 2, 3]

    pos_bytes = b"".join(struct.pack("<fff", *p) for p in positions)
    uv_bytes = b"".join(struct.pack("<ff", *u) for u in uvs)
    idx_bytes = struct.pack("<6H", *indices)
    idx_padded = idx_bytes + b"\x00" * ((4 - len(idx_bytes) % 4) % 4)

    # 生成一张 8x8 红色 PNG 嵌入 bufferView
    buf_png = io.BytesIO()
    Image.new("RGBA", (8, 8), (220, 30, 40, 255)).save(buf_png, format="PNG")
    png_bytes = buf_png.getvalue()

    bin_data = bytearray()
    def add_blob(b):
        while len(bin_data) % 4:
            bin_data.append(0)
        off = len(bin_data)
        bin_data.extend(b)
        return off, len(b)

    pos_off, pos_len = add_blob(pos_bytes)
    uv_off, uv_len = add_blob(uv_bytes)
    idx_off, idx_len = add_blob(idx_padded)
    img_off, img_len = add_blob(png_bytes)

    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "indices": 2, "material": 0}]}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"bufferView": 3, "mimeType": "image/png"}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": pos_off, "byteLength": pos_len},
            {"buffer": 0, "byteOffset": uv_off, "byteLength": uv_len},
            {"buffer": 0, "byteOffset": idx_off, "byteLength": idx_len},
            {"buffer": 0, "byteOffset": img_off, "byteLength": img_len},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 4, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 6, "type": "SCALAR"},
        ],
        "buffers": [{"byteLength": len(bin_data)}],
    }
    jbytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    jbytes += b" " * ((4 - len(jbytes) % 4) % 4)
    bbytes = bytes(bin_data)
    total = 12 + 8 + len(jbytes) + 8 + len(bbytes)
    with open(path, "wb") as f:
        f.write(struct.pack("<4sII", b"glTF", 2, total))
        f.write(struct.pack("<II", len(jbytes), 0x4E4F534A))
        f.write(jbytes)
        f.write(struct.pack("<II", len(bbytes), 0x004E4942))
        f.write(bbytes)


def test_glb_to_obj_png_conversion(tmp_path: Path):
    glb = tmp_path / "my_char.glb"
    make_synthetic_glb(glb, height=0.5)

    obj_p, png_p, base, stats = glb_to_obj_and_png(glb, tmp_path / "out", target_height=2.0)
    assert base == "my_char" and obj_p.exists() and png_p.exists()
    obj_text = obj_p.read_text(encoding="utf-8")
    assert "o my_char\n" in obj_text  # 模型对象名与文件名一致
    png_img = Image.open(png_p)
    assert png_img.size == (8, 8) and png_img.mode == "RGBA"
    ys = [float(ln.split()[2]) for ln in obj_text.splitlines() if ln.startswith("v ")]
    assert abs(min(ys) - 0.0) < 1e-4  # 脚底对齐 y=0
    # EV-VIS-SCALE：官方 OBJ 1 方块 = 100 单位，target_height=2.0 → 200 单位（2 方块高）
    assert abs(max(ys) - 200.0) < 1e-3
    assert stats["height_units"] == 200.0 and stats["units_per_block"] == 100.0
    assert stats["triangles"] == 2


def test_direct_model_import_formats(tmp_path: Path):
    """游戏文件框只接受 .obj/.glb/.fbx/.bbmodel 原始模型文件（zip 会被拒绝）。"""
    obj = tmp_path / "crate.obj"
    obj.write_text("mtllib crate.mtl\no crate\nv 0 0 0\n", encoding="utf-8")
    for p, method in (
        (obj, "obj_direct"),
        (tmp_path / "m.glb", "glb_direct"),
        (tmp_path / "m.fbx", "fbx_direct"),
        (tmp_path / "m.bbmodel", "bbmodel_direct"),
    ):
        if not p.exists():
            p.write_bytes(b"x")
        pkg = prepare_model_package(p, out_dir=tmp_path / "out", target_height=2.0)
        assert pkg["ok"] is True and pkg["import_method"] == method
        assert Path(pkg["import_file"]) == p.resolve()
        assert pkg["model_object_name"] == p.stem

    with pytest.raises(ValueError):
        prepare_model_package(obj, package_format="obj_zip")
    bad = tmp_path / "pack.zip"
    bad.write_bytes(b"PK")
    with pytest.raises(ValueError):
        prepare_model_package(bad)


def test_fbx_direct_package(tmp_path: Path):
    fbx = tmp_path / "weapon.fbx"
    fbx.write_bytes(b"Kaydara FBX Binary  \x00")
    res = prepare_model_package(fbx, out_dir=tmp_path / "out", package_format="auto")
    assert res["ok"] and res["import_method"] == "fbx_direct"


def test_candidate_strings():
    assert candidate_model_strings("UGCPackage_s_123456789012") == ["UGCPackage_s_123456789012"]
    cands = candidate_model_strings("123456789012")
    assert cands[:3] == ["UGCObj_123456789012", "UGCOmod_123456789012", "UGCPackage_s_123456789012"]


def _make_two_material_glb(path: Path) -> None:
    """两材质共享同一 POSITION（VRoid 式拆分）：验证顶点紧凑化 + 图集 UV 重映射。"""
    positions = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0),
                 (99.0, 99.0, 99.0)]  # 第 5 个顶点未被任何索引引用
    uvs = [(0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (0.0, 0.0), (0.5, 0.5)]
    idx0, idx1 = [0, 1, 2], [0, 2, 3]
    pos_b = b"".join(struct.pack("<fff", *v) for v in positions)
    uv_b = b"".join(struct.pack("<ff", *v) for v in uvs)
    i0_b = struct.pack("<3H", *idx0) + b"\x00\x00"
    i1_b = struct.pack("<3H", *idx1) + b"\x00\x00"
    b_red, b_blue = io.BytesIO(), io.BytesIO()
    Image.new("RGBA", (8, 8), (220, 30, 40, 255)).save(b_red, format="PNG")
    Image.new("RGBA", (4, 4), (30, 60, 220, 255)).save(b_blue, format="PNG")
    blobs = [pos_b, uv_b, i0_b, i1_b, b_red.getvalue(), b_blue.getvalue()]
    bin_data = bytearray()
    views = []
    for b in blobs:
        while len(bin_data) % 4:
            bin_data.append(0)
        off = len(bin_data)
        bin_data.extend(b)
        views.append({"buffer": 0, "byteOffset": off, "byteLength": len(b)})
    gltf = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [
            {"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "indices": 2, "material": 0},
            {"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "indices": 3, "material": 1}]}],
        "materials": [
            {"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}},
            {"pbrMetallicRoughness": {"baseColorTexture": {"index": 1}}}],
        "textures": [{"source": 0}, {"source": 1}],
        "images": [{"bufferView": 4, "mimeType": "image/png"},
                   {"bufferView": 5, "mimeType": "image/png"}],
        "bufferViews": views,
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 5, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 5, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 3, "type": "SCALAR"},
            {"bufferView": 3, "componentType": 5123, "count": 3, "type": "SCALAR"}],
        "buffers": [{"byteLength": len(bin_data)}],
    }
    jbytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    jbytes += b" " * ((4 - len(jbytes) % 4) % 4)
    bbytes = bytes(bin_data)
    total = 12 + 8 + len(jbytes) + 8 + len(bbytes)
    with open(path, "wb") as f:
        f.write(struct.pack("<4sII", b"glTF", 2, total))
        f.write(struct.pack("<II", len(jbytes), 0x4E4F534A))
        f.write(jbytes)
        f.write(struct.pack("<II", len(bbytes), 0x004E4942))
        f.write(bbytes)


def test_glb_multi_material_compacts_vertices_and_builds_atlas(tmp_path: Path):
    glb = tmp_path / "anime.glb"
    _make_two_material_glb(glb)
    obj_p, png_p, base, stats = glb_to_obj_and_png(glb, tmp_path / "out", target_height=2.0)
    assert stats["triangles"] == 2
    # 旧行为每个 primitive 写全部 5 个顶点（共 10）；紧凑化后仅 3+3=6，未引用顶点不落盘
    assert stats["vertices"] == 6
    vs = [ln for ln in obj_p.read_text(encoding="utf-8").splitlines() if ln.startswith("v ")]
    assert len(vs) == 6
    assert stats["atlas"] == {"images": 2, "grid": [2, 1], "tile": 512}
    assert Image.open(png_p).size == (1024, 512)
    vts = [tuple(map(float, ln.split()[1:3])) for ln in obj_p.read_text(encoding="utf-8").splitlines()
           if ln.startswith("vt ")]
    assert len(vts) == 6 and all(0.0 <= u <= 1.0 and 0.0 <= v <= 1.0 for u, v in vts)
    # 第二个 primitive 的 UV 落在图集右半区（u>=0.5）；glTF uv(0,1)（左上角）
    # → 图集内 (0.5, 0.0)（贴图顶行）→ OBJ v=1-0=0.0
    right = [(round(u, 4), round(v, 4)) for u, v in vts[3:]]
    assert all(u >= 0.5 for u, _ in right)
    assert (0.5, 0.0) in right and (0.5, 1.0) in right
