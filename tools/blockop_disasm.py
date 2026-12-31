#!/usr/bin/env python3
"""blockop_disasm.py — 带间接跳转解析的虚表槽语义恢复。

vtable_disasm.py 的增强版：
  - 解析增量链接 thunk 链: jmp qword ptr [rip+d] → 读映像内 qword → 真实 RVA
  - 递归跟随 thunk 直到真实函数
  - 输出真实函数的反汇编 + call 目标 + rip 引用

用法:
    python tools/blockop_disasm.py <dll> <vtable_rva> [--slots 0-59] [--maxfuncs 80] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sdk_verify import Pe  # noqa: E402

from capstone import Cs, CS_ARCH_X86, CS_MODE_64

_md = Cs(CS_ARCH_X86, CS_MODE_64)


def read_bytes(pe: Pe, rva: int, n: int):
    sec = pe.section_of(rva)
    if sec is None:
        return None
    off = rva - sec.va
    return sec.data[off:off + n]


def disasm(code: bytes, base_rva: int, max_insn: int):
    out = []
    for insn in list(_md.disasm(code, base_rva))[:max_insn]:
        out.append((insn.mnemonic, insn.op_str, insn.size, insn.address))
    return out


def resolve_indirect_jmp(pe: Pe, insns, func_rva: int):
    """解析 `jmp qword ptr [rip + d]`：读映像 qword 得绝对 VA → RVA。"""
    for m, o, s, a in insns[:2]:
        if m == "jmp" and "rip + " in o and "[" in o:
            try:
                disp = int(o.split("rip + ")[1].split("]")[0], 16)
            except Exception:
                return None
            # rip = 下一条指令地址
            tbl_rva = a + s + disp
            q = pe.read_qword(tbl_rva)
            if q is None:
                return None
            rva = q - pe.image_base
            if 0 < rva < 0x40000000:
                return rva
    return None


def follow_thunk(pe: Pe, rva: int, hops: int = 8):
    """跟随 thunk 链返回真实函数 (rva, hops, 链路)。"""
    chain = [rva]
    for _ in range(hops):
        code = read_bytes(pe, rva, 16)
        if code is None:
            return rva, len(chain), chain
        insns = disasm(code, rva, 3)
        if not insns:
            return rva, len(chain), chain
        m, o, s, a = insns[0]
        if m == "jmp" and o.startswith("0x"):
            rva = int(o, 16)  # capstone 已按 base_rva 算好绝对目标
            chain.append(rva)
        elif m == "jmp" and "[rip" in o:
            nxt = resolve_indirect_jmp(pe, insns, rva)
            if nxt is None or nxt == rva:
                return rva, len(chain), chain
            rva = nxt
            chain.append(rva)
        else:
            return rva, len(chain), chain
    return rva, len(chain), chain


def analyze_final(pe: Pe, rva: int, depth: int = 48) -> dict:
    code = read_bytes(pe, rva, depth * 10 + 64)
    if code is None:
        return {"rva": hex(rva), "error": "bad_section"}
    insns = disasm(code, rva, depth)
    mn = [i[0] for i in insns]
    ops = [i[1] for i in insns]
    info: dict = {"rva": hex(rva)}

    # 粗分类
    if not insns:
        info["class"] = "no_data"
    elif mn[0] == "ret":
        info["class"] = "stub_empty"
    elif mn[0] == "xor" and ops[0] == "eax, eax" and len(mn) > 1 and mn[1] == "ret":
        info["class"] = "stub_zero"
    elif mn[0] == "mov" and "[rcx" in ops[0] and mn[-1] in ("ret", "retn") \
            and all(m in ("mov", "movzx", "movsx", "add", "ret") for m in mn):
        info["class"] = "getter"
    else:
        info["class"] = "normal"
        info["disasm"] = [f"{a:#x}: {m} {o}" for m, o, s, a in insns]
        calls = []
        for m, o, s, a in insns:
            if m == "call":
                t = o.split()[-1]
                if t.startswith("0x") and "]" not in t:
                    # call 可能也是间接 thunk，跟随
                    fr, _, _ = follow_thunk(pe, int(t, 16))
                    calls.append(hex(fr))
                else:
                    calls.append(t)
        if calls:
            info["calls"] = calls
        # rip 引用（数据/字符串）
        refs = []
        for m, o, s, a in insns:
            if "[rip" in o:
                try:
                    if "rip + " in o:
                        disp = int(o.split("rip + ")[1].split("]")[0], 16)
                    else:
                        disp = -int(o.split("rip - ")[1].split("]")[0], 16)
                    refs.append(hex(a + s + disp))
                except Exception:
                    pass
        if refs:
            info["rip_refs"] = refs
    return info


def analyze_slot(pe: Pe, func_rva: int) -> dict:
    real, hops, chain = follow_thunk(pe, func_rva)
    info = {"rva": hex(func_rva)}
    if hops > 1:
        info["thunk_chain"] = [hex(x) for x in chain]
        info["hops"] = hops
    info.update(analyze_final(pe, real))
    return info


def vtable_slots(pe: Pe, vt_rva: int, max_funcs: int):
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
    ap.add_argument("target")
    ap.add_argument("--slots", default="")
    ap.add_argument("--maxfuncs", type=int, default=80)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    pe = Pe(Path(args.dll))
    vt_rva = int(args.target, 16)

    allslots = vtable_slots(pe, vt_rva, args.maxfuncs)
    sel = None
    if args.slots:
        sel = set()
        for part in args.slots.split(","):
            if "-" in part:
                a, b = part.split("-")
                sel.update(range(int(a), int(b) + 1))
            else:
                sel.add(int(part))

    result = {"vtable_rva": hex(vt_rva), "func_count": len(allslots), "slots": {}}
    for i, frva in enumerate(allslots):
        if sel is not None and i not in sel:
            continue
        result["slots"][i] = analyze_slot(pe, frva)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"vtable @{result['vtable_rva']}  funcs={result['func_count']}")
        for i, info in result["slots"].items():
            line = f"[{i:>2}] {info['rva']}  {info.get('class', '?')}"
            if info.get("hops"):
                line += f"  (thunk x{info['hops']})"
            if info.get("calls"):
                line += f"  calls={info['calls'][:4]}"
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
