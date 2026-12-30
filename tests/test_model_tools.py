"""Tests for GLB conversion, packaging, and model candidate string helpers."""
from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path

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


def test_glb_to_obj_zip(tmp_path: Path):
    glb = tmp_path / "my_char.glb"
    make_synthetic_glb(glb, height=0.5)

    pkg = prepare_model_package(glb, out_dir=tmp_path / "out", target_height=2.0)
    assert pkg["ok"] is True
    assert pkg["import_method"] == "obj_zip"
    zpath = Path(pkg["import_file"])
    assert zpath.exists()

    with zipfile.ZipFile(zpath) as z:
        assert sorted(z.namelist()) == ["my_char.obj", "my_char.png"]  # 扁平结构，无文件夹
        obj_text = z.read("my_char.obj").decode("utf-8")
        assert "o my_char\n" in obj_text  # 模型对象名与文件名一致
        png_img = Image.open(io.BytesIO(z.read("my_char.png")))
        assert png_img.size == (8, 8) and png_img.mode == "RGBA"

    ys = [float(ln.split()[2]) for ln in obj_text.splitlines() if ln.startswith("v ")]
    assert abs(min(ys) - 0.0) < 1e-4  # 脚底对齐 y=0
    assert abs(max(ys) - 2.0) < 1e-4  # 高度缩放到 2.0
    assert pkg["stats"]["triangles"] == 2


def test_fbx_direct_package(tmp_path: Path):
    fbx = tmp_path / "weapon.fbx"
    fbx.write_bytes(b"Kaydara FBX Binary  \x00")
    res = prepare_model_package(fbx, out_dir=tmp_path / "out", package_format="auto")
    assert res["ok"] and res["import_method"] == "fbx_direct"


def test_candidate_strings():
    assert candidate_model_strings("UGCPackage_s_123456789012") == ["UGCPackage_s_123456789012"]
    cands = candidate_model_strings("123456789012")
    assert cands[:3] == ["UGCObj_123456789012", "UGCOmod_123456789012", "UGCPackage_s_123456789012"]
