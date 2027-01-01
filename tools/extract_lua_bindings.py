#!/usr/bin/env python3
"""extract_lua_bindings.py — 从 libSandboxGame.dll 巨型 Lua 注册函数提取全部 Lua↔C 注册对。

背景（docs/blockop_re.md §9.2）：
  巨型注册函数 0x16c63a0-0x16d6e53 内的注册模式为
      lea rdx, [rip+名串]        ; Lua 侧明文名
      lea r8,  [rip+C函数]       ; C 实现函数 RVA（或 thunk）
      call [rip+IAT]            ; lua51 注册调用（lua_pushcclosure / lua_settable 等）
  一次扫描可全量恢复 Lua↔C 注册对（上次现场扫得 2007 对，本次固化为表文件复用）。

用法:
    python tools/extract_lua_bindings.py <game_dir> [--out runtime/lua_bindings]
产出:
    <out>.json  结构化全表（含 IAT 导入名、thunk 解析、分类标签）
    <out>.csv   平面表（lua_name, c_func_rva, call_import, offset, tag, note）
    <out>.md    人类可读索引（分类统计 + 关键入口摘录）
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from thunk_map import PeRaw  # noqa: E402
from capstone import Cs, CS_ARCH_X86, CS_MODE_64  # noqa: E402

_md = Cs(CS_ARCH_X86, CS_MODE_64)

# 巨型注册函数边界（阶段 3 已确认）
REG_FUNC_START = 0x16C63A0
REG_FUNC_END = 0x16D6E53

# 关键词分类标签（写入口 / 读入口 / 实体 / UI ...）
TAG_RULES = [
    ("write", re.compile(r"set|place|fill|destroy|replace|remove|create|spawn|add|kill|del")),
    ("read", re.compile(r"get|query|check|is|has|exist|count|find|size|length")),
    ("entity", re.compile(r"actor|player|creature|monster|pet|npc|team")),
    ("block", re.compile(r"block")),
    ("world", re.compile(r"world|map|area|region|chunk|weather|time")),
    ("item", re.compile(r"item|inventory|backpack|bag|equip")),
    ("ui", re.compile(r"gui|ui|chat|msg|notify|tips")),
    ("event", re.compile(r"event|hook|trigger|listen")),
    ("render", re.compile(r"mesh|model|anim|effect|particle|camera|light|sound|audio")),
    ("data", re.compile(r"data|storage|keyvalue|var|config|save|load")),
]

# libtolua 混淆导入名 → 注册种类（实测：函数全指代码、变量指访问器代码、
# 常量指 .rdata 值指针；以 c_func_rva 落段交叉验证，2027-01-01）
KIND_BY_IMPORT = {
    "tkggWEeInXHz9h": "func",   # C 函数注册（1241）
    "ycWqTJNV9KuEE1": "var",    # 成员变量访问器（703，rva=getter）
    "e9KlCyd6RlIK": "const",    # 常量/枚举值指针（63，rva 落 .rdata）
}

NOTE_OVERRIDES = {
    "setBlockEx": "写入口主链：→0x1bf5560→World槽128/85（崩溃#2后禁直调本体）",
    "setBlockAll": "写入口：内核=World 虚表槽 85 纯写入原语",
    "setBlockAir": "写入口：置空块",
    "destroyBlock": "写入口：破坏方块",
    "destroyBlockEx": "写入口：破坏方块（扩展参数）",
    "replaceBlock": "写入口：替换方块",
    "setBlockData": "写入口：写方块数据",
    "getBlockID": "读入口：与写入 blockid 同空间（605 实测）",
    "PlaceBlock": "Lua 层包装（Block.lua 校验/染色转换后才到 setBlockEx）",
}


def is_plausible_lua_name(s: str | None) -> bool:
    if not s or not (1 <= len(s) <= 128):
        return False
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s))


def tag_for(name: str) -> list[str]:
    low = name.lower()
    tags = [t for t, rx in TAG_RULES if rx.search(low)]
    return tags or ["other"]


def locate_registration_range(game_dir: Path) -> tuple[int, int, str]:
    """版本抗漂移定位：不依赖写死 RVA，用锚点字符串（setBlockEx / setBlockAll）的 LEA 交叉引用反查 .pdata 函数边界。"""
    from pe_xref import PE
    pe = PE(str(game_dir / "libSandboxGame.dll"))
    for anchor in (b"setBlockEx", b"setBlockAll"):
        ss = [(r, s) for r, s in pe.find_strings(anchor) if s.encode() == anchor]
        refs = pe.lea_refs_to([r for r, _ in ss])
        fns = sorted({(fn[0], fn[1]) for _, _, fn in refs}, key=lambda x: x[1] - x[0], reverse=True)
        big = [f for f in fns if 0 < f[1] - f[0] and f[1] - f[0] >= 20000]
        if big:
            return big[0][0], big[0][1], anchor.decode()
    raise SystemExit("未能通过锚点字符串定位巨型 Lua 注册函数（锚点字符串可能被改名或保护壳加密）")


def extract(game_dir: Path, reg_start: int | None = None, reg_end: int | None = None):
    main = PeRaw(game_dir / "libSandboxGame.dll")

    # IAT 槽 → 导入名（call [rip+X] 落点解析）
    iat = {}
    for dll, funcs in main.imports():
        for slot, fname in funcs:
            iat[slot] = (dll, fname)

    if reg_start is None or reg_end is None:
        lo, hi, _ = locate_registration_range(game_dir)
    else:
        lo, hi = reg_start, reg_end
    blob = main.read(lo, hi - lo)
    if not blob:
        raise SystemExit(f"注册函数区间读不到: {lo:#x}-{hi:#x}")

    pairs = []
    pend_rdx = None   # 最近一次 lea rdx, [rip+X] 解析出的字符串
    pend_r8 = None    # 最近一次 lea r8, [rip+X] 解析出的函数 RVA
    for ins in _md.disasm(blob, lo):
        m = ins.op_str if ins.mnemonic == "lea" else None
        if m:
            rm = re.fullmatch(r"(r[a-z0-9]{1,3}), \[rip ([+-]) (0x[0-9a-f]+)\]", m)
            if rm:
                reg = rm.group(1)
                sign = 1 if rm.group(2) == "+" else -1
                disp = sign * int(rm.group(3), 16)
                target = ins.address + ins.size + disp
                if reg == "rdx":
                    s = main.cstr(target)
                    pend_rdx = (target, s) if is_plausible_lua_name(s) else None
                elif reg == "r8":
                    pend_r8 = target
        elif ins.mnemonic == "call":
            cm = re.fullmatch(r"qword ptr \[rip \+ (0x[0-9a-f]+)\]", ins.op_str)
            if cm:
                iat_rva = ins.address + ins.size + int(cm.group(1), 16)
                hit = iat.get(iat_rva)
                if hit and pend_rdx and pend_r8:
                    dll, imp = hit
                    pairs.append({
                        "lua_name": pend_rdx[1],
                        "name_str_rva": hex(pend_rdx[0]),
                        "c_func_rva": hex(pend_r8),
                        "call_import": f"{dll}!{imp}",
                        "at_rva": hex(ins.address),
                        # C 函数本体若是 FF25 thunk，标出（写入口直调时会碰到）
                        "c_func_is_thunk": bool(main.read(pend_r8, 2) == b"\xff\x25"),
                    })
            pend_rdx = pend_r8 = None  # call 后清空挂起状态
        # 其他指令不重置（lea rdx 与 call 之间常夹杂 mov/xor 等）
    return main, pairs


def annotate(main: PeRaw, pairs: list[dict]):
    exec_ranges = [(s[1], s[1] + s[2]) for s in main.sections if len(s) >= 3 and (s[0] == ".text" or s[0].startswith(".text"))]
    for p in pairs:
        name = p["lua_name"]
        imp = p["call_import"].split("!", 1)[1] if "!" in p["call_import"] else ""
        kind = KIND_BY_IMPORT.get(imp)
        if kind is None:
            # 版本更新若导致 libtolua 混淆导入名重排，按目标地址是否落在可执行节推断 func/const（var 标记 inferred_var）
            rva = int(p["c_func_rva"], 16)
            in_exec = any(a <= rva < b for a, b in exec_ranges)
            kind = "func" if in_exec else "const"
            p["kind_inferred"] = True
        p["kind"] = kind
        p["tags"] = tag_for(name)
        p["note"] = NOTE_OVERRIDES.get(name, "")
    return pairs


def write_outputs(out_base: Path, pairs: list[dict]):
    out_base.parent.mkdir(parents=True, exist_ok=True)

    json_path = out_base.with_suffix(".json")
    json_path.write_text(json.dumps({
        "source": "libSandboxGame.dll 注册函数",
        "scan_range": [hex(REG_FUNC_START), hex(REG_FUNC_END)],
        "count": len(pairs),
        "kind_legend": {"func": "C 函数注册", "var": "成员变量访问器", "const": "常量/枚举值指针"},
        "pairs": pairs,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    csv_path = out_base.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["lua_name", "kind", "c_func_rva", "call_import", "tags", "note", "at_rva", "c_func_is_thunk"])
        for p in pairs:
            w.writerow([p["lua_name"], p["kind"], p["c_func_rva"], p["call_import"],
                        "|".join(p["tags"]), p["note"], p["at_rva"], p["c_func_is_thunk"]])

    # 分类统计 + 写入口摘录
    from collections import Counter
    cnt = Counter(t for p in pairs for t in p["tags"])
    imp_cnt = Counter(p["call_import"] for p in pairs)
    hot = [p for p in pairs if p["note"]]
    md = ["# Lua↔C 注册对索引（自动生成，勿手改）", "",
          f"- 来源：libSandboxGame.dll `{hex(REG_FUNC_START)}-{hex(REG_FUNC_END)}`，共 **{len(pairs)} 对**"
          f"（去重后 {len({p['lua_name'] for p in pairs})} 个名字，重名多为多库同名注册）",
          f"- 全表：`runtime/lua_bindings.csv` / `.json`（列：lua_name, c_func_rva, call_import, tags, note）",
          "- 提取工具：`tools/extract_lua_bindings.py <game_dir>`（可对新版本重跑）", "",
          "## 注册调用分布（libtolua 混淆导入名）", ""]
    md += [f"- `{imp}`: {n}" for imp, n in imp_cnt.most_common()]
    md += ["", "## 分类统计", ""]
    md += [f"- {t}: {n}" for t, n in cnt.most_common()]
    md += ["", "## 关键入口（有 note 标注）", "", "| lua_name | c_func_rva | note |", "|---|---|---|"]
    md += [f"| {p['lua_name']} | {p['c_func_rva']} | {p['note']} |" for p in hot]
    md_path = out_base.with_suffix(".md")
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    return json_path, csv_path, md_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game_dir")
    ap.add_argument("--out", default="runtime/lua_bindings")
    ap.add_argument("--auto-range", action="store_true",
                    help="忽略写死的 REG_FUNC_START/END，用锚点字符串自动定位注册函数区间（版本更新后推荐）")
    args = ap.parse_args()
    if args.auto_range:
        lo, hi, anchor = locate_registration_range(Path(args.game_dir))
        print(f"自动定位注册函数: {hex(lo)}-{hex(hi)}（锚点 {anchor}）")
        main_pe, pairs = extract(Path(args.game_dir), lo, hi)
    else:
        main_pe, pairs = extract(Path(args.game_dir))
    annotate(main_pe, pairs)
    jp, cp, mp = write_outputs(Path(args.out), pairs)
    names = sorted({p["lua_name"] for p in pairs})
    print(f"提取 {len(pairs)} 对（去重后 {len(names)} 个名字）")
    print(f"  {jp}\n  {cp}\n  {mp}")
    dups = len(pairs) - len(names)
    if dups:
        print(f"  注意：{dups} 个重名注册（同名不同 C 函数或重复注册）")


if __name__ == "__main__":
    main()
