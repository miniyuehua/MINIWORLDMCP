#!/usr/bin/env python3
"""vtable_disasm.py — 静态虚表槽语义恢复（纯读盘，不触游戏内存）。

用法:
    python tools/vtable_disasm.py <dll路径> <vtable RVA|类名> [--slots 0-24] [--depth 24]

对每个槽位的目标函数做轻量反汇编并归类:
  - getter   : mov reg,[rcx+off]; ret
  - stub     : xor eax,eax / ret 等空实现
  - thunk    : jmp 到其他函数
  - normal   : 其余（列出前 N 条指令与调用目标）
配合 DumpSDK 头文件（含 hexrays 签名注释）恢复槽语义。
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sdk_verify import Pe  # noqa: E402

try:
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
except ImportError:
    print("需要 capstone: python -m pip install capstone", file=sys.stderr)
    raise


def read_bytes(pe: Pe, rva: int, n: int) -> bytes | None:
    sec = pe.section_of(rva)
    if sec is None:
        return None
    off = rva - sec.va
    return sec.data[off:off + n]


def disasm(code: bytes, rva: int, max_insn: int):
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    out = []
    for insn in list(md.disasm(code, 0))[:max_insn]:
        out.append((insn.mnemonic, insn.op_str, insn.size, insn.address))
    return out


def classify(insns):
    """对指令序列做粗分类。"""
    if not insns:
        return "no_data"
    mn = [i[0] for i in insns]
    ops = [i[1] for i in insns]
    # ret-only / xor eax,eax; ret
    if mn[0] == "ret" or (mn[0] == "xor" and ops[0] == "eax, eax" and len(mn) > 1 and mn[1] == "ret"):
        return "stub_empty"
    # mov reg, [rcx+off]; ret  ->  getter
    if mn[0] == "mov" and "[rcx" in ops[0] and mn[-1] in ("ret", "retn"):
        mid = all(m in ("mov", "movzx", "movsx", "add", "ret") for m in mn)
        if mid:
            return "getter"
    # xor eax,eax ... ret  (常量返回)
    if mn[0] == "xor" and ops[0] == "eax, eax" and mn[-1] == "ret":
        return "stub_zero"
    # jmp-only thunk
    if mn[0] == "jmp" and len(mn) == 1:
        return "thunk"
    return "normal"


def resolve_rip(insns, rva: int, pe: Pe):
    """解析 rip 相对寻址引用（字符串/数据）。"""
    refs = []
    for mnemonic, op_str, _size, addr in insns:
        if "[rip" in op_str:
            try:
                disp = int(op_str.split("rip + ")[1].split("]")[0], 16) if "rip + " in op_str \
                    else -int(op_str.split("rip - ")[1].split("]")[0], 16)
            except Exception:
                continue
            next_addr = addr + 7  # 近似：rip 指向下一条
            target = next_addr + disp
            refs.append(hex(target))
    return refs


def analyze_func(pe: Pe, rva: int, depth: int) -> dict:
    code = read_bytes(pe, rva, depth * 12 + 32)
    if code is None:
        return {"rva": hex(rva), "error": "bad_section"}
    insns = disasm(code, rva, depth)
    cls = classify(insns)
    info: dict = {"rva": hex(rva), "class": cls}
    if cls == "normal":
        info["disasm"] = [f"{a:#x}: {m} {o}" for m, o, s, a in insns]
        info["rip_refs"] = resolve_rip(insns, rva, pe)
        calls = [o.split()[-1] for m, o, s, a in insns if m == "call"]
        if calls:
            info["calls"] = calls
    elif cls == "getter":
        info["disasm"] = [f"{m} {o}" for m, o, s, a in insns[:4]]
    elif cls == "thunk":
        # 解析 jmp 目标
        code2 = read_bytes(pe, rva, 16)
        if code2:
            for m, o, s, a in disasm(code2, rva, 2):
                if m == "jmp" and o.startswith("0x"):
                    t = int(o, 16) + rva  # capstone 相对目标
                    info["target"] = hex(t)
    return info


def vtable_slots(pe: Pe, vt_rva: int, max_funcs: int = 64) -> list[int]:
    slots = []
    for i in range(max_funcs):
        q = pe.read_qword(vt_rva + i * 8)
        if q is None:
            break
        frva = q - pe.image_base
        if not (0 < frva < 0x40000000):
            break
        slots.append(frva)
    return slots


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dll")
    ap.add_argument("target", help="vtable RVA (hex, 0x 前缀可选) 或类名")
    ap.add_argument("--slots", default="", help="例如 0-24 或 21,22,23,24")
    ap.add_argument("--depth", type=int, default=24)
    ap.add_argument("--maxfuncs", type=int, default=64)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    pe = Pe(Path(args.dll))

    # 定位 vtable RVA
    if args.target.lower().startswith("0x") or args.target.isdigit():
        vt_rva = int(args.target, 16)
    else:
        # 类名 → TD → COL → vtable
        cols = {}
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sdk_verify import scan_type_descriptors, scan_cols, build_vtable_map
        tds = scan_type_descriptors(pe)
        cols = scan_cols(pe)
        vtmap = build_vtable_map(pe, cols)
        want = args.target.lstrip("V")
        found = None
        for col_rva, vt in vtmap.items():
            name = tds.get(cols.get(col_rva, -1), "")
            # ".?AVScriptBridge@@" -> "ScriptBridge"；也剥 V 前缀
            short = name.rsplit("?", 1)[-1].split("@")[0].lstrip("V")
            if short == want:
                found = vt
                break
        if found is None:
            print(json.dumps({"error": "class_not_found", "target": args.target}))
            return 1
        vt_rva = found

    slots = vtable_slots(pe, vt_rva, args.maxfuncs)
    if args.slots:
        sel = set()
        for part in args.slots.split(","):
            if "-" in part:
                a, b = part.split("-")
                sel.update(range(int(a), int(b) + 1))
            else:
                sel.add(int(part))
        slots = [s for i, s in enumerate(slots) if i in sel]

    result = {"vtable_rva": hex(vt_rva), "func_count": len(vtable_slots(pe, vt_rva, args.maxfuncs)),
              "slots": {}}
    for i, frva in enumerate(vtable_slots(pe, vt_rva, args.maxfuncs)):
        if args.slots and i not in sel:
            continue
        result["slots"][i] = analyze_func(pe, frva, args.depth)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"vtable @{result['vtable_rva']}  funcs={result['func_count']}")
        for i, info in result["slots"].items():
            line = f"[{i:>2}] {info['rva']}  {info['class']}"
            if info.get("target"):
                line += f" -> {info['target']}"
            print(line)
            for d in info.get("disasm", [])[:6]:
                print(f"      {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
