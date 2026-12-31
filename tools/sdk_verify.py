#!/usr/bin/env python3
"""sdk_verify.py — DumpSDK 版本漂移检测器（布局无关比对）。

解析本地 libSandboxGame.dll 的 MSVC x64 RTTI（TypeDescriptor / CompleteObjectLocator / vtable），
与 MiniWorld_cn-DumpSDK 头文件中记录的 类名 -> vtable -> 函数槽数 做跨版本对比：

  1. 类身份匹配率：SDK 类（规范化名称后）在当前 DLL 中还能找到多少？
  2. 结构漂移： relocated 后的 vtable 函数槽数与 SDK 记录是否一致？
  3. 版本对抗信号：类名前缀/段布局变化（旧 V 前缀类名、.text 暴涨等）。

比对策略与游戏内布局无关——不信任 SDK 记录的绝对 RVA（游戏 2026-12-31 版本已全段重排），
而是在新 DLL 里通过 vtable[-1] -> COL -> TypeDescriptor 重新定位每个类的 vtable。
扫描方法移植自 editorpromax/MiniWorld_cn-DumpSDK SRC/main.cpp。

用法：
  python tools/sdk_verify.py --dll "D:/path/libSandboxGame.dll" \
      --sdk-dir "C:/path/MiniWorld_cn-DumpSDK" [--json runtime/sdk_verify_report.json]

仅用于本地调试与学习研究。
"""
from __future__ import annotations

import argparse
import json
import mmap
import re
import struct
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# 最小 PE 解析（仅 PE32+，无需第三方依赖）
# ---------------------------------------------------------------------------

SEC_CODE_EXEC = 0x20000000  # IMAGE_SCN_MEM_EXECUTE
SEC_INITIALIZED = 0x00000040  # IMAGE_SCN_CNT_INITIALIZED_DATA


class Section:
    __slots__ = ("name", "va", "vsize", "raw_off", "raw_size", "chars", "data")

    def __init__(self, name: str, va: int, vsize: int, raw_off: int, raw_size: int, chars: int, data: bytes):
        self.name, self.va, self.vsize = name, va, vsize
        self.raw_off, self.raw_size, self.chars = raw_off, raw_size, chars
        self.data = data

    def contains(self, rva: int) -> bool:
        return self.va <= rva < self.va + max(self.vsize, self.raw_size)

    @property
    def is_exec(self) -> bool:
        return bool(self.chars & SEC_CODE_EXEC)

    @property
    def is_rdata_like(self) -> bool:
        return (self.chars & SEC_INITIALIZED) and not self.is_exec


class Pe:
    def __init__(self, path: Path):
        self.path = path
        self._f = open(path, "rb")
        self._mm = mmap.mmap(self._f.fileno(), 0, access=mmap.ACCESS_READ)
        self.data = self._mm
        self.sections: list[Section] = []
        self.image_base = self._parse()

    def close(self) -> None:
        self._mm.close()
        self._f.close()

    def _parse(self) -> int:
        d = self.data
        e_lfanew = struct.unpack_from("<I", d, 0x3C)[0]
        if d[e_lfanew:e_lfanew + 4] != b"PE\x00\x00":
            raise ValueError("not a PE file")
        coff = e_lfanew + 4
        nsec = struct.unpack_from("<H", d, coff + 2)[0]
        opt_size = struct.unpack_from("<H", d, coff + 16)[0]
        opt = coff + 20
        magic = struct.unpack_from("<H", d, opt)[0]
        if magic != 0x20B:
            raise ValueError("only PE32+ (x64) supported")
        image_base = struct.unpack_from("<Q", d, opt + 24)[0]
        sec_off = opt + opt_size
        for i in range(nsec):
            o = sec_off + i * 40
            name = d[o:o + 8].split(b"\x00", 1)[0].decode("ascii", "replace")
            vsize, va, raw_size, raw_off = struct.unpack_from("<IIII", d, o + 8)
            chars = struct.unpack_from("<I", d, o + 36)[0]
            raw = bytes(d[raw_off:raw_off + raw_size]) if raw_size else b""
            self.sections.append(Section(name, va, vsize, raw_off, raw_size, chars, raw))
        return image_base

    def section_of(self, rva: int) -> Section | None:
        for s in self.sections:
            if s.contains(rva):
                return s
        return None

    def is_exec_rva(self, rva: int) -> bool:
        s = self.section_of(rva)
        return s is not None and s.is_exec

    def read_qword(self, rva: int) -> int | None:
        s = self.section_of(rva)
        if s is None:
            return None
        off = rva - s.va
        if off + 8 > len(s.data):
            return None
        return struct.unpack_from("<Q", s.data, off)[0]


# ---------------------------------------------------------------------------
# RTTI 扫描（移植自 main.cpp，bytes.find/iter_unpack 加速）
# ---------------------------------------------------------------------------

def scan_type_descriptors(pe: Pe) -> dict[int, str]:
    """td_rva -> 原始类名（'.?AV...'）。TypeDescriptor: vfptr(8) + spare(8)=0 + name."""
    out: dict[int, str] = {}
    for sec in pe.sections:
        if not sec.is_rdata_like or sec.raw_size < 0x20:
            continue
        data = sec.data
        pos = data.find(b".?A")
        while pos != -1:
            td_off = pos - 0x10  # name 位于 TD+0x10
            if td_off >= 0 and td_off % 8 == 0:
                spare = struct.unpack_from("<Q", data, td_off + 8)[0]
                if spare == 0:
                    end = data.find(b"\x00", pos, pos + 512)
                    if end != -1 and end - pos <= 512:
                        out[sec.va + td_off] = data[pos:end].decode("utf-8", "replace")
            pos = data.find(b".?A", pos + 1)
    return out


def scan_cols(pe: Pe) -> dict[int, int]:
    """col_rva -> td_rva。COL(x64, 24B): sig=1, offset, cdOffset, pTD, pCHD, pSelf==自身."""
    out: dict[int, int] = {}
    for sec in pe.sections:
        if ".rdata" not in sec.name or sec.raw_size < 24:
            continue
        data = sec.data
        pos = data.find(b"\x01\x00\x00\x00")
        while pos != -1:
            if pos % 4 == 0 and pos + 24 <= len(data):
                sig, off_, cd, ptd, pchd, pself = struct.unpack_from("<IIIIII", data, pos)
                if off_ <= 0x1000 and cd <= 0x1000 and ptd and pchd and pself == sec.va + pos:
                    out[sec.va + pos] = ptd
            pos = data.find(b"\x01\x00\x00\x00", pos + 1)
    return out


def build_vtable_map(pe: Pe, cols: dict[int, int]) -> dict[int, int]:
    """col_rva -> vtable_rva。扫描 .rdata 中的 qword：值指向某 COL 即 vtable[-1]，vtable 在其后。"""
    out: dict[int, int] = {}
    base = pe.image_base
    for sec in pe.sections:
        if ".rdata" not in sec.name or sec.raw_size < 16:
            continue
        data = sec.data
        for i in range(0, len(data) - 8, 8):
            c = struct.unpack_from("<Q", data, i)[0] - base
            if c in cols:
                out[c] = sec.va + i + 8
    return out


def count_vtable_funcs(pe: Pe, vtable_rva: int, max_funcs: int = 512) -> int:
    n = 0
    for i in range(max_funcs):
        q = pe.read_qword(vtable_rva + i * 8)
        if q is None:
            break
        frva = q - pe.image_base
        if frva > 0xFFFFFFF or not pe.is_exec_rva(frva):
            break
        n += 1
    return n


# ---------------------------------------------------------------------------
# 类名规范化（与 main.cpp 同策略；跨版本匹配再剥 V 前缀）
# ---------------------------------------------------------------------------

def strip_rtti_prefix(raw: str) -> str:
    for pfx in (".?AW4", ".?AV", ".?AU"):
        i = raw.find(pfx)
        if i != -1:
            raw = raw[i + len(pfx):]
            break
    return raw[:-2] if raw.endswith("@@") else raw


def sanitize_name(raw: str) -> str:
    m = strip_rtti_prefix(raw)
    if not m:
        return "Unknown"
    parts = [p for p in m.split("@") if p]
    parts.reverse()
    out = "::".join(re.sub(r"[^A-Za-z0-9_]", "_", p) for p in parts)
    if out[0].isdigit():
        out = "_" + out
    return out


def match_key(name: str) -> str:
    """跨版本匹配键：剥掉旧版混淆用的 V 类前缀（VScriptBridge -> ScriptBridge）。

    只对"单个 V + 大写字母"的形态剥离，避免误伤 V 开头的普通词（如 VRect 无害情形也剥，
    但两侧同规则应用，不影响匹配一致性）。
    """
    if name.startswith("V") and len(name) > 1 and (name[1].isupper() or name[1] == "?"):
        return name[1:]
    return name


def last_component(name: str) -> str:
    return name.split("::")[-1]


# ---------------------------------------------------------------------------
# SDK 头文件解析
# ---------------------------------------------------------------------------

CLASS_RE = re.compile(r"^// Class: (.+?)\s*$")
VTBL_RE = re.compile(r"^// vtable RVA: 0x([0-9A-Fa-f]+)\s+funcs: (\d+)")


def parse_sdk_headers(sdk_dir: Path) -> list[dict]:
    entries = []
    for h in sorted(sdk_dir.glob("MiniWorld_SDK*.h")):
        cls: str | None = None
        for line in h.read_text(encoding="utf-8", errors="replace").splitlines():
            m = CLASS_RE.match(line)
            if m:
                cls = m.group(1)
                continue
            m = VTBL_RE.match(line)
            if m and cls:
                entries.append({
                    "class": cls, "vtable_rva": int(m.group(1), 16),
                    "funcs": int(m.group(2)), "header": h.name,
                })
                cls = None
    return entries


# ---------------------------------------------------------------------------
# 校验主流程
# ---------------------------------------------------------------------------

FOCUS_DEFAULT = [
    "VScriptBridge", "VScriptBridgeBlock", "VCallLuaFunctionCommand",
    "VCallLuaGMFunctionCommand", "VLoadLuaCommand", "VMainWorldProxy",
    "VGameMode", "VTriggerComponent", "VEcosystemManager",
    "VBlockBaseTable", "VBlockBed", "VWorldCanvas",
]


def verify(dll_path: Path, sdk_dir: Path, focus: list[str]) -> dict:
    t0 = time.time()
    pe = Pe(dll_path)
    sec_sum = {s.name: {"va": s.va, "size": s.raw_size} for s in pe.sections}
    print(f"[1/5] PE 解析: {dll_path.name}  base=0x{pe.image_base:X}")
    for s in pe.sections:
        print(f"      {s.name:<8} va=0x{s.va:<8X} raw=0x{s.raw_size:<8X} {'EXEC' if s.is_exec else 'data'}")

    tds = scan_type_descriptors(pe)
    cols = scan_cols(pe)
    print(f"[2/5] TypeDescriptor: {len(tds)}   COL: {len(cols)}")
    vmap = build_vtable_map(pe, cols)
    print(f"[3/5] vtable(经 COL 反查定位): {len(vmap)}")

    # 新 DLL 的类索引: 规范化名 -> td_rva；td_rva -> [(vtable_rva, nfuncs)]
    td_name: dict[int, str] = {}
    for rva, raw in tds.items():
        td_name[rva] = sanitize_name(raw)
    td_to_vts: dict[int, list[dict]] = {}
    col_of_td: dict[int, list[int]] = {}
    for col_rva, td_rva in cols.items():
        col_of_td.setdefault(td_rva, []).append(col_rva)
    for td_rva, col_list in col_of_td.items():
        vts = []
        for c in col_list:
            v = vmap.get(c)
            if v is not None:
                vts.append({"vtable_rva": v, "funcs": count_vtable_funcs(pe, v)})
        if vts:
            td_to_vts[td_rva] = vts

    name_index: dict[str, int] = {}
    for td_rva, name in td_name.items():
        name_index.setdefault(match_key(last_component(name)), td_rva)
        name_index.setdefault(match_key(name), td_rva)

    entries = parse_sdk_headers(sdk_dir)
    print(f"[4/5] SDK 头文件类: {len(entries)}")

    results, stat = [], {"matched": 0, "funcs_drift": 0, "no_vtable": 0, "missing": 0}
    renamed_pairs = []
    for e in entries:
        rec = {"class": e["class"], "sdk_rva": e["vtable_rva"], "sdk_funcs": e["funcs"], "header": e["header"]}
        td = name_index.get(match_key(last_component(e["class"]))) or name_index.get(match_key(e["class"]))
        if td is None:
            rec["status"] = "missing"
            stat["missing"] += 1
            results.append(rec)
            continue
        rec["cur_name"] = td_name[td]
        if td_name[td] != e["class"]:
            renamed_pairs.append({"sdk": e["class"], "new": td_name[td]})
        vts = td_to_vts.get(td)
        if not vts:
            rec["status"] = "no_vtable"
            stat["no_vtable"] += 1
            results.append(rec)
            continue
        # 多继承类有多个 vtable：SDK 记录的是其中之一，任一槽数一致即算结构匹配
        exact = [v for v in vts if v["funcs"] == e["funcs"]]
        if exact:
            rec.update(cur_rva=exact[0]["vtable_rva"], cur_funcs=e["funcs"], vtable_count=len(vts))
            rec["status"] = "matched"
            stat["matched"] += 1
        else:
            best = min(vts, key=lambda v: abs(v["funcs"] - e["funcs"]))
            rec.update(cur_rva=best["vtable_rva"], cur_funcs=best["funcs"], vtable_count=len(vts))
            rec["status"] = "funcs_drift"
            rec["funcs_delta"] = best["funcs"] - e["funcs"]
            stat["funcs_drift"] += 1
        results.append(rec)

    # 类集合 diff（规范化后）
    sdk_keys = {match_key(last_component(e["class"])) for e in entries}
    new_keys = {match_key(last_component(n)) for n in td_name.values()}
    missing_keys = sorted(sdk_keys - new_keys)
    added_keys = sorted(new_keys - sdk_keys)

    focus_report = []
    for name in focus:
        cand = [r for r in results if r["class"] == name or last_component(r["class"]) == name]
        focus_report.append(cand[0] if cand else {"class": name, "status": "not_in_sdk"})

    total = len(entries)
    report = {
        "dll": str(dll_path), "sdk_dir": str(sdk_dir),
        "image_base": pe.image_base, "sections": sec_sum,
        "td_count": len(tds), "col_count": len(cols), "vtable_count": len(vmap),
        "sdk_classes": total,
        "status_counts": stat,
        "identity_match_rate": round((stat["matched"] + stat["funcs_drift"]) / max(1, total), 4),
        "struct_match_rate": round(stat["matched"] / max(1, total), 4),
        "renamed_count": len(renamed_pairs),
        "renamed_sample": renamed_pairs[:30],
        "missing_in_new_dll": missing_keys[:80],
        "missing_count": len(missing_keys),
        "new_classes_count": len(added_keys),
        "new_classes_sample": added_keys[:60],
        "focus": focus_report,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    report["results"] = results
    pe.close()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="DumpSDK 版本漂移检测（布局无关）")
    ap.add_argument("--dll", required=True)
    ap.add_argument("--sdk-dir", required=True)
    ap.add_argument("--json", default="")
    ap.add_argument("--focus", default=",".join(FOCUS_DEFAULT))
    args = ap.parse_args()

    rep = verify(Path(args.dll), Path(args.sdk_dir), [s.strip() for s in args.focus.split(",") if s.strip()])

    print()
    print("=" * 68)
    print(f"SDK 类总数          : {rep['sdk_classes']}")
    print(f"类身份匹配          : {rep['status_counts']['matched'] + rep['status_counts']['funcs_drift']}"
          f"  ({rep['identity_match_rate']:.1%})   其中改名: {rep['renamed_count']}")
    print(f"  虚表槽数一致      : {rep['status_counts']['matched']}  ({rep['struct_match_rate']:.1%})")
    print(f"  虚表槽数漂移      : {rep['status_counts']['funcs_drift']}")
    print(f"  类在但无虚表      : {rep['status_counts']['no_vtable']}")
    print(f"  类消失            : {rep['status_counts']['missing']}")
    print(f"新 DLL 新增类       : {rep['new_classes_count']}  例: {', '.join(rep['new_classes_sample'][:8])}")
    print(f"耗时                : {rep['elapsed_sec']}s")
    print("-" * 68)
    print("关键类状态:")
    for f in rep["focus"]:
        line = f"  {f['class']:<30} {f['status']}"
        if f.get("cur_rva"):
            line += f"  新rva 0x{f['cur_rva']:X}  funcs {f['sdk_funcs']}->{f['cur_funcs']}"
            if f["status"] == "funcs_drift":
                line += f"  (Δ{f.get('funcs_delta', 0):+d})"
        if f.get("cur_name") and f["cur_name"] != f["class"]:
            line += f"  改名: {f['cur_name']}"
        print(line)

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n完整报告: {out}")
    return 0 if rep["identity_match_rate"] > 0.5 else 1


if __name__ == "__main__":
    sys.exit(main())
