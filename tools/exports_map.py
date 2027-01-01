#!/usr/bin/env python3
"""exports_map.py — 导出表锚点快照（docs/longevity.md §5 落地项 1）。

版本更新时 .text 会整体重排导致 RVA 失效，但兄弟 DLL 的导出名与导出序号表
相对稳定。本工具离线扫描 game_dir 下所有 DLL 的导出表，产出锚点快照；
不同版本间 diff 即可识别哪些兄弟 DLL 导出被改/删/增，配合 RTTI 自推导与
runtime/lua_bindings.csv 做版本漂移诊断。

用法:
    python tools/exports_map.py <game_dir> [--out runtime/exports_map.json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from thunk_map import PeRaw  # noqa: E402


def snapshot(game_dir: Path) -> dict:
    dlls = []
    for p in sorted(game_dir.glob("*.dll")):
        try:
            pe = PeRaw(p)
            exps = pe.exports()
        except Exception:
            continue
        if not exps:
            continue
        names = sorted(n for n in exps if n)
        blob = "\n".join(names).encode("utf-8")
        dlls.append({
            "name": p.name,
            "size": p.stat().st_size,
            "export_count": len(exps),
            "export_names_sha256": hashlib.sha256(blob).hexdigest(),
            "exports": exps,
        })
    return {
        "game_dir": str(game_dir),
        "dll_count": len(dlls),
        "total_exports": sum(d["export_count"] for d in dlls),
        "dlls": dlls,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game_dir")
    ap.add_argument("--out", default="runtime/exports_map.json")
    args = ap.parse_args()
    data = snapshot(Path(args.game_dir))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{data['dll_count']} DLLs, {data['total_exports']} exports -> {out}")


if __name__ == "__main__":
    main()
