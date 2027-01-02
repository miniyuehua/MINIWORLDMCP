"""Model conversion & packaging helpers for MiniWorld UGC3.0 import.

Supported inputs:
  - .glb  -> pure-python GLB parser -> <base>.obj + <base>.png -> flat zip
  - .obj  -> normalized <base>.obj + <base>.png -> flat zip (uses sibling texture or solid color)
  - .fbx  -> direct FBX path (UGC3.0 PC 1.43+ supports direct external FBX import) or zip
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import struct
import time
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

from .config import RUNTIME_DIR, get_config

ID_PATTERNS = [
    re.compile(r"r2_\d{8,}_\d+"),
    re.compile(r"UGCPackage_s_\d{8,}"),
    re.compile(r"UGCObj_\d{8,}"),
    re.compile(r"UGCOmod_\d{8,}"),
    re.compile(r"r[01]_\d{8,}_\d+"),
]
SNOWFLAKE_RE = re.compile(r"(?<!\d)\d{12,22}(?!\d)")


# ---------------------------------------------------------------------------
# Minimal 4x4 matrix helpers (column-major, glTF convention)
# ---------------------------------------------------------------------------
def _identity() -> list[float]:
    return [1.0, 0.0, 0.0, 0.0,
            0.0, 1.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0]


def _mat_mul(a: list[float], b: list[float]) -> list[float]:
    out = [0.0] * 16
    for col in range(4):
        for row in range(4):
            out[col * 4 + row] = sum(a[k * 4 + row] * b[col * 4 + k] for k in range(4))
    return out


def _mat_from_trs(node: dict[str, Any]) -> list[float]:
    if "matrix" in node and isinstance(node["matrix"], list) and len(node["matrix"]) == 16:
        return [float(x) for x in node["matrix"]]
    t = node.get("translation", [0.0, 0.0, 0.0])
    q = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    s = node.get("scale", [1.0, 1.0, 1.0])
    x, y, z, w = [float(v) for v in q]
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    # rotation matrix (row-major R, written into column-major array)
    r00, r01, r02 = 1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)
    r10, r11, r12 = 2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)
    r20, r21, r22 = 2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)
    sx, sy, sz = float(s[0]), float(s[1]), float(s[2])
    return [
        r00 * sx, r10 * sx, r20 * sx, 0.0,
        r01 * sy, r11 * sy, r21 * sy, 0.0,
        r02 * sz, r12 * sz, r22 * sz, 0.0,
        float(t[0]), float(t[1]), float(t[2]), 1.0,
    ]


def _apply_mat_point(m: list[float], x: float, y: float, z: float) -> tuple[float, float, float]:
    return (
        m[0] * x + m[4] * y + m[8] * z + m[12],
        m[1] * x + m[5] * y + m[9] * z + m[13],
        m[2] * x + m[6] * y + m[10] * z + m[14],
    )


def _apply_mat_dir(m: list[float], x: float, y: float, z: float) -> tuple[float, float, float]:
    nx, ny, nz = m[0] * x + m[4] * y + m[8] * z, m[1] * x + m[5] * y + m[9] * z, m[2] * x + m[6] * y + m[10] * z
    l = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    return nx / l, ny / l, nz / l


# ---------------------------------------------------------------------------
# GLB parsing
# ---------------------------------------------------------------------------
_COMP_FMT = {5120: ("b", 1), 5121: ("B", 1), 5122: ("h", 2), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}
_TYPE_COUNT = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


def _read_glb(path: Path) -> tuple[dict[str, Any], bytes]:
    raw = path.read_bytes()
    if len(raw) < 20 or raw[:4] != b"glTF":
        raise ValueError(f"不是有效的 GLB 文件: {path}")
    magic, version, length = struct.unpack_from("<4sII", raw, 0)
    if version != 2:
        raise ValueError(f"仅支持 glTF 2.0 GLB，当前 version={version}")
    offset = 12
    json_chunk, bin_chunk = b"", b""
    while offset + 8 <= min(len(raw), length):
        clen, ctype = struct.unpack_from("<II", raw, offset)
        offset += 8
        data = raw[offset:offset + clen]
        offset += clen
        if ctype == 0x4E4F534A:  # JSON
            json_chunk = data
        elif ctype == 0x004E4942:  # BIN\0
            bin_chunk = data
    gltf = json.loads(json_chunk.decode("utf-8"))
    return gltf, bin_chunk


def _read_accessor(gltf: dict[str, Any], bin_data: bytes, idx: int) -> list[tuple[float, ...]]:
    acc = gltf["accessors"][idx]
    if "sparse" in acc:
        raise ValueError("暂不支持 sparse accessor 的 GLB，请先用 Blender 导出非稀疏网格")
    count = int(acc["count"])
    ctype, csize = _COMP_FMT[acc["componentType"]]
    ncomp = _TYPE_COUNT[acc["type"]]
    esize = csize * ncomp
    bv = gltf["bufferViews"][acc["bufferView"]]
    stride = int(bv.get("byteStride", esize))
    base_off = int(bv.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
    fmt = "<" + ctype * ncomp
    out = []
    for i in range(count):
        off = base_off + i * stride
        out.append(struct.unpack_from(fmt, bin_data, off))
    return out


def _extract_glb_image(glb_path: Path, gltf: dict[str, Any], bin_data: bytes) -> Image.Image | None:
    imgs = gltf.get("images", [])
    for img in imgs:
        pil = None
        if "bufferView" in img:
            bv = gltf["bufferViews"][img["bufferView"]]
            off = int(bv.get("byteOffset", 0))
            blen = int(bv["byteLength"])
            data = bin_data[off:off + blen]
            pil = Image.open(io.BytesIO(data))
        elif "uri" in img:
            uri = img["uri"]
            if uri.startswith("data:"):
                b64 = uri.split(",", 1)[1]
                pil = Image.open(io.BytesIO(base64.b64decode(b64)))
            else:
                ext_file = (glb_path.parent / uri).resolve()
                if ext_file.exists():
                    pil = Image.open(ext_file)
        if pil is not None:
            return pil.convert("RGBA")
    return None


def _first_base_color(gltf: dict[str, Any]) -> tuple[int | None, tuple[int, int, int, int]]:
    mats = gltf.get("materials", [])
    for m in mats:
        pbr = m.get("pbrMetallicRoughness", {})
        tex = pbr.get("baseColorTexture")
        fac = pbr.get("baseColorFactor", [1.0, 1.0, 1.0, 1.0])
        rgba = tuple(max(0, min(255, int(round(float(v) * 255)))) for v in fac[:4])
        if tex and "index" in tex:
            t_idx = int(tex["index"])
            src = gltf.get("textures", [{}])[t_idx].get("source")
            if src is not None:
                return int(src), rgba
    return None, (255, 255, 255, 255)


def _mat_texture_spec(gltf: dict[str, Any], mat: Any) -> tuple[str, Any]:
    """材质 → 贴图规格：("img", 图源索引) 或 ("color", rgba 常量色)。"""
    mats = gltf.get("materials", [])
    if mat is not None and 0 <= int(mat) < len(mats):
        pbr = mats[int(mat)].get("pbrMetallicRoughness", {})
        fac = pbr.get("baseColorFactor", [1.0, 1.0, 1.0, 1.0])
        rgba = tuple(max(0, min(255, int(round(float(v) * 255)))) for v in fac[:4])
        tex = pbr.get("baseColorTexture")
        if tex and "index" in tex:
            t_idx = int(tex["index"])
            src = gltf.get("textures", [{}])[t_idx].get("source")
            if src is not None:
                return ("img", int(src))
        return ("color", rgba)
    imgs = gltf.get("images", [])
    if len(imgs) == 1:
        return ("img", 0)
    return ("color", (230, 230, 230, 255))


def _build_texture_atlas(
    glb_path: Path,
    gltf: dict[str, Any],
    bin_data: bytes,
    prim_records: list[tuple],
    max_image_size: int = 1024,
) -> tuple[Image.Image, list[tuple[int, int]], int, int, int]:
    """多材质 GLB → 单张图集（EV-ANIME）。

    官方 OBJ 包只认 body.png 单贴图；VRoid/VRM 角色一个网格按 17 个材质切成 67 个
    primitive、各用不同贴图（29 张）。把每个材质的贴图缩到 tile 尺寸拼成 cols×rows
    网格图集，同时把该 primitive 的 UV 换算到对应格子内。
    返回 (atlas_img, per-primitive 的 (col,row), cols, rows, tile)。
    """
    specs: list[tuple[str, Any]] = []
    idx_of: dict[tuple[str, Any], int] = {}
    prim_spec: list[int] = []
    for rec in prim_records:
        key = _mat_texture_spec(gltf, rec[4])
        if key not in idx_of:
            idx_of[key] = len(specs)
            specs.append(key)
        prim_spec.append(idx_of[key])
    n = len(specs)
    cols = max(1, math.ceil(math.sqrt(n)))
    rows = max(1, math.ceil(n / cols))
    tile = max(32, min(512, int(max_image_size) // cols, int(max_image_size) // rows))
    atlas = Image.new("RGBA", (cols * tile, rows * tile), (255, 255, 255, 0))
    for k, (kind, val) in enumerate(specs):
        col, row = k % cols, k // cols
        if kind == "img" and 0 <= int(val) < len(gltf.get("images", [])):
            single = dict(gltf)
            single["images"] = [gltf["images"][int(val)]]
            img = _extract_glb_image(glb_path, single, bin_data)
            if img is None:
                img = Image.new("RGBA", (tile, tile), (230, 230, 230, 255))
        else:
            img = Image.new("RGBA", (tile, tile), val if kind == "color" else (230, 230, 230, 255))
        if img.size != (tile, tile):
            img = img.resize((tile, tile), Image.LANCZOS)
        atlas.paste(img.convert("RGBA"), (col * tile, row * tile))
    positions = [(k % cols, k // cols) for k in prim_spec]
    return atlas, positions, cols, rows, tile


def _parse_obj_with_texture(obj_path: Path, work_dir: Path) -> tuple[Path, Path, str]:
    base = re.sub(r"[^A-Za-z0-9_]", "_", obj_path.stem) or "model"
    tex_src: Path | None = None
    # 优先同名 png，其次解析 .mtl 中的 map_Kd
    for cand in obj_path.with_suffix(".png"), obj_path.parent / f"{obj_path.stem}.png":
        if cand.exists():
            tex_src = cand
            break
    mtl_match = re.findall(r"mtllib\s+(.+)", obj_path.read_text(encoding="utf-8", errors="ignore"))
    for mtl_name in mtl_match:
        mtl_path = obj_path.parent / mtl_name.strip()
        if mtl_path.exists() and tex_src is None:
            for line in mtl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.lower().startswith("map_kd "):
                    cand = (mtl_path.parent / line[7:].strip().split()[-1])
                    if cand.exists():
                        tex_src = cand
                        break

    tmp_dir = work_dir / f"_obj_norm_{int(time.time() * 1000)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out_obj = tmp_dir / f"{base}.obj"
    out_png = tmp_dir / f"{base}.png"

    raw_lines = obj_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    new_lines = [f"o {base}"]
    obj_has_mtllib = False
    for ln in raw_lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("mtllib "):
            if not obj_has_mtllib:
                continue  # 移除外部 mtl 引用，避免找不到材质文件
            continue
        if s.startswith("usemtl "):
            continue
        if s.startswith("o ") or s.startswith("g "):
            continue
        new_lines.append(ln)
    with open(out_obj, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(new_lines) + "\n")

    if tex_src and tex_src.exists():
        Image.open(tex_src).convert("RGBA").save(out_png, format="PNG")
    else:
        Image.new("RGBA", (64, 64), (230, 230, 230, 255)).save(out_png, format="PNG")
    return out_obj, out_png, base


# 官方 OBJ 包单位（EV-VIS-SCALE 实证）：离线解密 22 个官方 Mod .uasset，
# 方块/角色尺寸落在 0..100 量级（如 100×100×100 立方体 = 1 个方块），即 1 方块 = 100 模型单位。
# glTF/VRM 常以米为单位，target_height=2.0 表示 2 个方块高 → OBJ y 必须缩放到 200 单位，
# 否则 2 单位模型只有 0.02 方块，挂载指标 submesh=1/finished=true 全绿但画面中是「透明空气」。
UNITS_PER_BLOCK = 100.0


def glb_to_obj_and_png(
    glb_path: Path,
    out_dir: Path,
    target_height: float | None = 2.0,
    ground_origin: bool = True,
    flip_z: bool = False,
    flip_uv_v: bool = True,
    max_image_size: int = 1024,
) -> tuple[Path, Path, str, dict[str, Any]]:
    glb_path = Path(glb_path)
    gltf, bin_data = _read_glb(glb_path)
    nodes = gltf.get("nodes", [])

    # 构建父子关系，收集 (node_index, world_matrix)
    parents: dict[int, int] = {}
    for i, nd in enumerate(nodes):
        for c in nd.get("children", []):
            parents[int(c)] = i
    roots = list(gltf.get("scenes", [{}])[gltf.get("scene", 0)].get("nodes", [])) if gltf.get("scenes") else []
    if not roots:
        roots = [i for i in range(len(nodes)) if i not in parents]

    placements: list[tuple[int, list[float]]] = []

    def visit(ni: int, parent_mat: list[float]):
        local = _mat_from_trs(nodes[ni])
        world = _mat_mul(parent_mat, local)
        placements.append((ni, world))
        for ch in nodes[ni].get("children", []):
            visit(int(ch), world)

    for r in roots:
        visit(int(r), _identity())

    # 收集所有图元（位置/法线/UV/索引），并记录变换后顶点用于整体归一化
    prim_records = []
    all_world_pts: list[tuple[float, float, float]] = []

    for ni, world_m in placements:
        nd = nodes[ni]
        if "mesh" not in nd:
            continue
        mesh = gltf["meshes"][int(nd["mesh"])]
        for prim in mesh.get("primitives", []):
            if prim.get("mode", 4) != 4:  # 只处理 TRIANGLES
                continue
            attrs = prim.get("attributes", {})
            if "POSITION" not in attrs:
                continue
            positions = _read_accessor(gltf, bin_data, int(attrs["POSITION"]))
            normals = _read_accessor(gltf, bin_data, int(attrs["NORMAL"])) if "NORMAL" in attrs else None
            uvs = _read_accessor(gltf, bin_data, int(attrs["TEXCOORD_0"])) if "TEXCOORD_0" in attrs else None
            indices = (
                [int(t[0]) for t in _read_accessor(gltf, bin_data, int(prim["indices"]))]
                if "indices" in prim else list(range(len(positions)))
            )
            # 顶点紧凑化（EV-ANIME）：同一网格按材质拆多个 primitive 时每个 primitive 都
            # 引用完整 POSITION 数组，全量写入会让 OBJ 顶点数膨胀 N 倍（VRoid 角色实测
            # 707k 顶点 / 31k 三角形、obj 54MB）。只保留被索引实际引用的顶点。
            used: list[int] = []
            remap: dict[int, int] = {}
            compact: list[int] = []
            for vi in indices:
                ri = remap.get(vi)
                if ri is None:
                    ri = len(used)
                    remap[vi] = ri
                    used.append(vi)
                compact.append(ri)
            positions = [positions[i] for i in used]
            normals = [normals[i] for i in used] if normals is not None else None
            uvs = [uvs[i] for i in used] if uvs is not None else None
            indices = compact
            wpos = [_apply_mat_point(world_m, float(p[0]), float(p[1]), float(p[2])) for p in positions]
            wnrm = [_apply_mat_dir(world_m, float(n[0]), float(n[1]), float(n[2])) for n in normals] if normals else None
            all_world_pts.extend(wpos)
            prim_records.append((wpos, wnrm, uvs, indices, prim.get("material")))

    if not prim_records:
        raise ValueError("GLB 中未找到可导入的三角形网格数据")

    xs = [p[0] for p in all_world_pts]
    ys = [p[1] for p in all_world_pts]
    zs = [p[2] for p in all_world_pts]
    cx = (min(xs) + max(xs)) / 2.0
    cz = (min(zs) + max(zs)) / 2.0
    base_y = min(ys)
    height = max(ys) - min(ys) or 1.0
    scale = UNITS_PER_BLOCK * ((float(target_height) / height)
                               if target_height and float(target_height) > 0 else 1.0)

    def transform_pt(p):
        px = (p[0] - (cx if ground_origin else 0.0)) * scale
        py = (p[1] - (base_y if ground_origin else 0.0)) * scale
        pz = (p[2] - (cz if ground_origin else 0.0)) * scale
        if flip_z:
            pz = -pz
        return px, py, pz

    base = re.sub(r"[^A-Za-z0-9_]", "_", glb_path.stem) or "model"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    obj_path = out_dir / f"{base}.obj"
    png_path = out_dir / f"{base}.png"

    # 提取贴图：单材质单贴图保持原样；多材质（VRoid 角色等）拼图集并重映射 UV
    specs: list[tuple[str, Any]] = []
    _seen: dict[tuple[str, Any], int] = {}
    for rec in prim_records:
        k = _mat_texture_spec(gltf, rec[4])
        if k not in _seen:
            _seen[k] = len(specs)
            specs.append(k)
    atlas_meta = None
    prim_tiles: list[tuple[int, int] | None] = [None] * len(prim_records)
    if len(specs) <= 1:
        img_idx = specs[0][1] if specs and specs[0][0] == "img" else None
        rgba = specs[0][1] if specs and specs[0][0] == "color" else (255, 255, 255, 255)
        pil_img = None
        if img_idx is not None and int(img_idx) < len(gltf.get("images", [])):
            single = dict(gltf)
            single["images"] = [gltf["images"][int(img_idx)]]
            pil_img = _extract_glb_image(glb_path, single, bin_data)
        if pil_img is None:
            pil_img = _extract_glb_image(glb_path, gltf, bin_data)
        if pil_img is None:
            pil_img = Image.new("RGBA", (64, 64), rgba)
        if max(pil_img.size) > max_image_size:
            pil_img.thumbnail((max_image_size, max_image_size), Image.LANCZOS)
    else:
        pil_img, prim_tiles, a_cols, a_rows, a_tile = _build_texture_atlas(
            glb_path, gltf, bin_data, prim_records, max_image_size=max_image_size)
        atlas_meta = {"images": len(specs), "grid": [a_cols, a_rows], "tile": a_tile}
    pil_img.save(png_path, format="PNG")

    # 写 OBJ（一个合并的 o <base> 对象，符合官方“三处同名”要求）
    lines = [f"# Generated by MiniWorld MCP from {glb_path.name}", f"o {base}"]
    face_lines: list[str] = []
    v_offset, vt_offset, vn_offset = 1, 1, 1
    for (wpos, wnrm, uvs, indices, _mat), tile_pos in zip(prim_records, prim_tiles):
        if tile_pos is not None and uvs is not None:
            tcol, trow = tile_pos
            # 图集 UV：先取 u/v 的小数部分（支持平铺），再落到 [0,1] 格子内。
            # 边界精确等于 0/1 时保持 1.0（不能把 u=1.0 折回格子左缘，否则贴图错位半格）
            def _tf(t: float) -> float:
                f = t - math.floor(t)
                return 1.0 if (f == 0.0 and t > 0.0) else f
            uvs = [((tcol + _tf(float(u))) / a_cols, (trow + _tf(float(v))) / a_rows)
                   for u, v in uvs]
        for p in wpos:
            px, py, pz = transform_pt(p)
            lines.append(f"v {px:.5f} {py:.5f} {pz:.5f}")
        has_vt = uvs is not None
        has_vn = wnrm is not None
        if has_vt:
            for uv in uvs:
                v = (1.0 - float(uv[1])) if flip_uv_v else float(uv[1])
                lines.append(f"vt {float(uv[0]):.5f} {v:.5f}")
        if has_vn:
            for n in wnrm:
                nx, ny, nz = float(n[0]), float(n[1]), float(n[2])
                if flip_z:
                    nz = -nz
                lines.append(f"vn {nx:.5f} {ny:.5f} {nz:.5f}")
        for i in range(0, len(indices) - 2, 3):
            tri = [indices[i], indices[i + 1], indices[i + 2]]
            if flip_z:
                tri = [tri[0], tri[2], tri[1]]  # Z 镜像后反转绕序保持法线朝外
            parts = []
            for vi in tri:
                v_s = str(v_offset + vi)
                vt_s = str(vt_offset + vi) if has_vt else ""
                vn_s = str(vn_offset + vi) if has_vn else ""
                if has_vt and has_vn:
                    parts.append(f"{v_s}/{vt_s}/{vn_s}")
                elif has_vt:
                    parts.append(f"{v_s}/{vt_s}")
                elif has_vn:
                    parts.append(f"{v_s}//{vn_s}")
                else:
                    parts.append(v_s)
            face_lines.append("f " + " ".join(parts))
        v_offset += len(wpos)
        if has_vt:
            vt_offset += len(uvs)
        if has_vn:
            vn_offset += len(wnrm)
    with open(obj_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines + face_lines) + "\n")
    stats = {
        "vertices": sum(len(rec[0]) for rec in prim_records),
        "triangles": len(face_lines),
        "scale_factor": round(scale, 6),
        "height_units": round(height * scale, 4),
        "units_per_block": UNITS_PER_BLOCK,
    }
    if atlas_meta:
        stats["atlas"] = atlas_meta
    return obj_path, png_path, base, stats


DIRECT_MODEL_FORMATS = {
    ".obj": "obj_direct",
    ".glb": "glb_direct",
    ".fbx": "fbx_direct",
    ".bbmodel": "bbmodel_direct",
}


def prepare_model_package(
    input_path: str | Path,
    out_dir: str | Path | None = None,
    package_format: str = "auto",
    target_height: float | None = 2.0,
    flip_z: bool = False,
) -> dict[str, Any]:
    """Resolve the model file that the game's own import dialog consumes.

    实测（迷你世界 2.8.1，2027-01-01）：资源库「新增 -> 导入本地资源」系统文件框的过滤串是
    ``支持格式(*.fbx;*.FBX;*.bbmodel;*.BBMODEL;*.obj;*.OBJ;*.glb;*.GLB)``，需要直接选择模型文件；
    传 zip 会被游戏拒绝并弹出「哎呀，文件不能正常解析..」。选定后游戏调用
    ``data/ugc/tools/ModelImport/ModelImportExe.exe "<UgcAssetCache>/GameObject/upload<ts>/ModeImportSetting.ini" Binary``
    （cwd=游戏安装目录）异步转换出 <base>.mesh / <base>.importer，再弹出「导入设置」面板等待点击「确定」。
    所以这里不再打包 zip：直接返回原始模型文件；.obj 的 .mtl 与贴图由游戏转换器按相对路径读取
    （目录中需保留同目录的 mtl/贴图文件）。glb/fbx/bbmodel 未在真机逐一验证，但均在文件框过滤串中。
    """
    src = Path(input_path)
    if not src.exists():
        raise FileNotFoundError(str(src))
    ext = src.suffix.lower()
    if ext not in DIRECT_MODEL_FORMATS:
        raise ValueError(f"暂不支持的文件格式 {ext}，支持 .obj / .glb / .fbx / .bbmodel（游戏文件框直接选择模型文件）")
    if package_format not in ("auto", *DIRECT_MODEL_FORMATS.values()):
        raise ValueError("package_format=%s 不受支持：游戏文件框只接受直接模型文件（*.fbx;*.bbmodel;*.obj;*.glb），zip 会被拒绝" % package_format)

    base = re.sub(r"[^A-Za-z0-9_]", "_", src.stem) or "model"
    return {
        "ok": True,
        "import_file": str(src.resolve()),
        "import_method": DIRECT_MODEL_FORMATS[ext],
        "model_object_name": base,
        "stats": {"source": ext.lstrip("."), "bytes": src.stat().st_size},
        "note": ("游戏文件框直接选择模型文件（*.fbx;*.bbmodel;*.obj;*.glb，不支持 zip）。"
                 ".obj 的 mtl/贴图需与 obj 同目录并保持相对路径引用；选定后需在「导入设置」面板点击「确定」，"
                 "生成资源 ID 形如 importmodel_<resId>（如 importmodel_s_601249875678605317）。"),
    }


def candidate_model_strings(resource_id: str) -> list[str]:
    s = str(resource_id).strip()
    if s.startswith(("UGCPackage_", "UGCObj_", "UGCOmod_", "mob_", "item_", "block_", "itemprefab_", "r0_", "r1_", "r2_")):
        return [s]
    return [f"UGCObj_{s}", f"UGCOmod_{s}", f"UGCPackage_s_{s}", s]


# ---------------------------------------------------------------------------
# 磁盘变动扫描：捕获导入后新生成的模型资源 ID / 文件
# ---------------------------------------------------------------------------
def _watch_dirs(world_id: str | None = None) -> list[Path]:
    data = Path(get_config()["game_data_dir"])
    dirs = [
        data / "custommodel",
        data / "custommodel" / "import",
        data / "custommodel" / "fully",
        data / "custommodel_equip",
        data / "http" / "custommodels",
        # 资源库「导入设置 -> 确定」后的真实落盘位置（2027-01-01 真机实测）：缩略图 / 下载缓存
        data / "ugcres" / "uieditor",
        data / "sandbox" / "download",
    ]
    if world_id:
        w = data / f"w{world_id}"
        dirs.extend([w, w / "custommodel", w / "ugcassets"])
    else:
        try:
            for w in data.glob("w*"):
                if w.is_dir():
                    dirs.extend([w, w / "custommodel", w / "ugcassets"])
        except Exception:
            pass
    return [d for d in dirs if d.exists()]


def snapshot_model_files(world_id: str | None = None) -> dict[str, tuple[float, int]]:
    snap: dict[str, tuple[float, int]] = {}
    for d in _watch_dirs(world_id):
        try:
            for p in d.rglob("*"):
                if p.is_file() and p.suffix.lower() in (".cm", ".fcm", ".mf", ".fb", ".data", ".zip", ".prefab", ".mesh", ".importer"):
                    st = p.stat()
                    snap[str(p)] = (st.st_mtime, st.st_size)
        except Exception:
            continue
    return snap


def find_new_model_candidates(before: dict[str, tuple[float, int]], world_id: str | None = None,
                              after_snap: dict[str, tuple[float, int]] | None = None) -> dict[str, Any]:
    after = after_snap if after_snap is not None else snapshot_model_files(world_id)
    new_files = sorted(
        [p for p, meta in after.items() if p not in before or meta != before[p]],
        key=lambda p: after[p][0],
        reverse=True,
    )
    raw_ids: set[str] = set()
    model_strs: set[str] = set()

    for f in new_files:
        name = Path(f).name
        for rx in ID_PATTERNS:
            model_strs.update(rx.findall(name))
        # blockPhy_s_ 是碰撞物理体而非渲染模型，不混入候选
        if "blockPhy" in name:
            continue
        for num in SNOWFLAKE_RE.findall(name):
            raw_ids.add(num)
        try:
            fp = Path(f)
            if fp.stat().st_size < 1024 * 1024 and fp.suffix.lower() in (".mf", ".json", ".txt"):
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                for rx in ID_PATTERNS:
                    model_strs.update(rx.findall(txt))
                for num in SNOWFLAKE_RE.findall(txt):
                    raw_ids.add(num)
        except Exception:
            pass

    candidates: list[str] = []
    for m in sorted(model_strs):
        candidates.append(m)
    for num in sorted(raw_ids, reverse=True):
        for c in candidate_model_strings(num)[:3]:
            if c not in candidates:
                candidates.append(c)

    return {
        "changed_files": new_files[:40],
        "resource_ids": sorted(raw_ids, reverse=True)[:20],
        "model_str_candidates": candidates[:30],
    }
