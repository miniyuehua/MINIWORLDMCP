#!/usr/bin/env python3
"""thunk_map.py — 解析混淆导入 thunk 链，把虚表槽映射到真实实现。

背景：libSandboxGame.dll 的虚表槽大量指向 6 字节 FF25 间接跳转 thunk，
      `jmp qword ptr [rip+d]` → IAT 槽 → 兄弟 DLL 导出函数（导入名混淆）。

用法:
    python tools/thunk_map.py <game_dir> <vtable_rva> [--maxfuncs 80] [--slots 0-79]
      --resolve   连带在兄弟 DLL 导出表定位真实函数 RVA（并反汇编摘要）
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sdk_verify import Pe  # noqa: E402
from capstone import Cs, CS_ARCH_X86, CS_MODE_64  # noqa: E402

_md = Cs(CS_ARCH_X86, CS_MODE_64)


class PeRaw:
    """轻量 PE 解析（含导出/导入目录），不依赖 sdk_verify 的限制。"""

    def __init__(self, path: Path):
        self.path = path
        self.data = path.read_bytes()
        d = self.data
        e = struct.unpack_from("<I", d, 0x3C)[0]
        self.nsec = struct.unpack_from("<H", d, e + 6)[0]
        opt = e + 24
        self.image_base = struct.unpack_from("<Q", d, opt + 24)[0]
        dd = opt + 112  # PE32+
        self.dirs = [struct.unpack_from("<II", d, dd + i * 8) for i in range(16)]
        self.sections = []
        so = e + 24 + struct.unpack_from("<H", d, e + 20)[0]
        for i in range(self.nsec):
            off = so + i * 40
            name = d[off:off + 8].rstrip(b"\x00").decode(errors="replace")
            vs, va, rs, ro = struct.unpack_from("<IIII", d, off + 8)
            self.sections.append((name, va, vs, rs, ro))

    def rva2off(self, rva: int):
        for _n, va, vs, rs, ro in self.sections:
            if va <= rva < va + vs:
                o = ro + (rva - va)
                if o < len(self.data):
                    return o
        return None

    def read(self, rva: int, n: int):
        o = self.rva2off(rva)
        return None if o is None else self.data[o:o + n]

    def qword(self, rva: int):
        b = self.read(rva, 8)
        return None if b is None or len(b) < 8 else struct.unpack_from("<Q", b)[0]

    def cstr(self, rva: int, limit=256):
        b = self.read(rva, limit)
        if b is None:
            return None
        i = b.find(b"\x00")
        return b[:i].decode(errors="replace") if i >= 0 else b.decode(errors="replace")

    def imports(self):
        """返回 [(dll_name, [(iat_slot_rva, func_name_or_None)])]。"""
        rva, _sz = self.dirs[1]
        if not rva:
            return []
        out = []
        o = self.rva2off(rva)
        n = 0
        while True:
            ent = self.data[o + n * 20: o + n * 20 + 20]
            if ent == b"\x00" * 20:
                break
            oft, _ts, _fc, name_rva, fthunk = struct.unpack("<IIIII", ent)
            dll = self.cstr(name_rva)
            funcs = []
            lookup = oft if oft else fthunk
            lo = self.rva2off(lookup)
            k = 0
            while True:
                q = struct.unpack_from("<Q", self.data, lo + k * 8)[0]
                if q == 0:
                    break
                if q & 0x8000000000000000:
                    fname = f"#ordinal{q & 0xFFFF}"
                else:
                    fname = self.cstr(q + 2)
                funcs.append((fthunk + k * 8, fname))
                k += 1
            out.append((dll, funcs))
            n += 1
        return out

    def exports(self):
        """返回 {name: rva}。"""
        rva, _sz = self.dirs[0]
        if not rva:
            return {}
        o = self.rva2off(rva)
        (_f, _ts, _mv, _nm, _nb, nfuncs, nnames, af, an, ao) = struct.unpack_from(
            "<IIHHIIIIII", self.data, o)
        names_rva = struct.unpack_from("<I", self.data, o + 32)[0]
        addrs_rva = struct.unpack_from("<I", self.data, o + 28)[0]
        out = {}
        no = self.rva2off(names_rva)
        ado = self.rva2off(addrs_rva)
        for k in range(nnames):
            nrva = struct.unpack_from("<I", self.data, no + k * 4)[0]
            name = self.cstr(nrva)
            erva = struct.unpack_from("<I", self.data, ado + k * 4)[0]
            out[name] = erva
        return out


def disasm_summary(pe: PeRaw, rva: int, n=14):
    b = pe.read(rva, n * 12 + 32)
    if not b:
        return []
    return [f"{i.address:#x}: {i.mnemonic} {i.op_str}"
            for i in list(_md.disasm(b, rva))[:n]]


def map_vtable(game_dir: Path, vt_rva: int, maxfuncs: int, resolve: bool):
    main = PeRaw(game_dir / "libSandboxGame.dll")
    imps = main.imports()
    # IAT 槽 → (dll, name) 查找表
    iat = {}
    for dll, funcs in imps:
        for slot, fname in funcs:
            iat[slot] = (dll, fname)

    # 缓存兄弟 DLL 导出表
    exp_cache: dict[str, dict] = {}
    loaded: dict[str, PeRaw] = {}

    slots = []
    for i in range(maxfuncs):
        q = main.qword(vt_rva + i * 8)
        if q is None:
            break
        slots.append((i, q - main.image_base))

    result = {"vtable_rva": hex(vt_rva), "slots": {}}
    for i, frva in slots:
        info: dict = {"slot": i, "func_rva": hex(frva)}
        # 读 thunk 前 8 字节，找 FF25
        b = main.read(frva, 8)
        resolved = None
        if b and b[0] == 0xFF and b[1] == 0x25:
            disp = struct.unpack_from("<i", b, 2)[0]
            iat_rva = frva + 6 + disp
            info["iat_slot"] = hex(iat_rva)
            hit = iat.get(iat_rva)
            if hit:
                dll, fname = hit
                info["dll"] = dll
                info["import_name"] = fname
                if resolve:
                    if dll not in loaded:
                        p = game_dir / dll
                        if p.exists():
                            loaded[dll] = PeRaw(p)
                            exp_cache[dll] = loaded[dll].exports()
                    if dll in exp_cache and fname in exp_cache[dll]:
                        erva = exp_cache[dll][fname]
                        info["real_rva"] = hex(erva)
                        info["disasm"] = disasm_summary(loaded[dll], erva)
            if "real_rva" not in info:
                info["unresolved"] = True
        else:
            info["direct"] = True
        result["slots"][i] = info
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game_dir")
    ap.add_argument("vtable_rva")
    ap.add_argument("--maxfuncs", type=int, default=80)
    ap.add_argument("--resolve", action="store_true")
    args = ap.parse_args()
    vt = int(args.vtable_rva, 16)
    res = map_vtable(Path(args.game_dir), vt, args.maxfuncs, args.resolve)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
