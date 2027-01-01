#!/usr/bin/env python3
"""version_rebase.py — 版本更新后「高价值未公开资产」的锚点校验与快速重算工具（纯离线，不启动游戏）。

适用对象（硬编码 RVA 一旦版本重排就会失效的资产）：
  - libSandboxGame.dll 内部静态函数（ZipCrypto 密码构造函数/加解密函数、GetModelZipFileResType、
    ZipAssets、ParseModelStr 等的绑定与实现 RVA）；
  - ZipCrypto 加密包密码（用字节模式重新提取，并拿官方 .uasset 真解密做终极验证，不靠猜）；
  - Lua<->C 绑定全表（2007 对；用锚点字符串自动重定位巨型注册函数区间后重提，并 diff 出消失/新增的 Lua 名）；
  - lua51.dll C API 导出地址（按导出符号名稳定解析）与虚表槽知识库（给出复核命令）。

依赖：纯 Python 标准库 + capstone（注意：仓库 .venv 未装 capstone，请用系统 python 运行本脚本）。
用法：
  python tools/version_rebase.py init-baseline                 # 用当前已验证环境建立基线 runtime/version_manifest.json
  python tools/version_rebase.py rebase                        # 体检 + 自动重定位 + 输出 runtime/version_rebase_report.json
  python tools/version_rebase.py rebase --apply                # 确认无误后将重提的 lua_bindings 写回 runtime/ 主表
  python tools/version_rebase.py rebase --game-dir <目录> --sample-uasset <官方包> --data-dir <data目录>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT))

from pe_xref import PE  # noqa: E402
from thunk_map import PeRaw  # noqa: E402
from extract_lua_bindings import (  # noqa: E402
    NOTE_OVERRIDES,
    annotate,
    extract as extract_bindings,
    locate_registration_range,
    write_outputs,
)

MANIFEST_PATH = REPO_ROOT / "runtime" / "version_manifest.json"
REPORT_PATH = REPO_ROOT / "runtime" / "version_rebase_report.json"
BINDINGS_JSON = REPO_ROOT / "runtime" / "lua_bindings.json"
SLOT_KB_PATH = REPO_ROOT / "minworld_mcp" / "resources" / "slot_semantics.json"

# 版本重排敏感的内部函数锚点（RVA 来自当前已实测版本；重算时先比对掩码签名，再全 .text 唯一匹配重定位）
DEFAULT_ANCHORS = [
    ("libSandboxGame.dll", "zipcrypto_password_builder", 0x2E4CF70),
    ("libSandboxGame.dll", "zipcrypto_encrypt_zip", 0x2E4DC60),
    ("libSandboxGame.dll", "zip_unzip_temp_dir", 0x2E4D260),
    ("libSandboxGame.dll", "get_model_zip_type_binding", 0x1758D00),
    ("libSandboxGame.dll", "get_model_zip_type_impl", 0x1A5C4D0),
    ("libSandboxGame.dll", "zip_assets_binding", 0x1764590),
    ("libSandboxGame.dll", "zip_assets_impl", 0x1A81C70),
    ("libSandboxGame.dll", "parse_model_str_binding", 0x175A5F0),
    ("libSandboxGame.dll", "parse_model_str_impl", 0x1A6B9F0),
    ("libSandboxGame.dll", "check_map_resource_zip_ok", 0x1755CC0),
    ("libSandboxGame.dll", "update_resource_package", 0x175FC20),
]

TRACKED_MODULES = [
    "libSandboxGame.dll", "libtolua.dll", "libEngine.dll", "libMiniBaseEngine.dll",
    "lua51.dll", "luajit.dll", "MiniGameApp.exe",
]

LUA51_EXPORTS_OF_INTEREST = [
    "lua_pcall", "lua_pushcclosure", "lua_pushstring", "lua_pushlstring", "lua_tolstring",
    "lua_settop", "lua_gettop", "lua_pushinteger", "lua_pushboolean", "luaL_loadstring",
]


def sha256_file(p: Path) -> str | None:
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_game_dir(cli_dir: str = "") -> Path:
    cands = []
    if cli_dir:
        cands.append(Path(cli_dir))
    if os.environ.get("MW_GAME_INSTALL_DIR"):
        cands.append(Path(os.environ["MW_GAME_INSTALL_DIR"]))
    # stdlib winreg 查卸载项（无需 pywin32）
    if sys.platform.startswith("win"):
        import winreg
        subs = [
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for hive, sub in subs:
            try:
                with winreg.OpenKey(hive, sub) as k:
                    i = 0
                    while True:
                        try:
                            name = winreg.EnumKey(k, i)
                            i += 1
                            with winreg.OpenKey(k, name) as sk:
                                try:
                                    disp = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                                except OSError:
                                    continue
                                if "迷你世界" in disp:
                                    for field in ("InstallLocation", "DisplayIcon"):
                                        try:
                                            v = str(winreg.QueryValueEx(sk, field)[0]).strip('"')
                                        except OSError:
                                            continue
                                        if v:
                                            p = Path(v)
                                            cands.append(p if p.is_dir() else p.parent)
                        except OSError:
                            break
            except OSError:
                continue
    for c in cands:
        if (c / "libSandboxGame.dll").is_file():
            return c.resolve()
    raise SystemExit("找不到游戏安装目录（缺 libSandboxGame.dll）。请传 --game-dir 或设置 MW_GAME_INSTALL_DIR。")


def data_root_dir(cli_data_dir: str = "") -> Path:
    if cli_data_dir:
        return Path(cli_data_dir)
    if os.environ.get("MW_GAME_DATA_DIR"):
        return Path(os.environ["MW_GAME_DATA_DIR"])
    from minworld_mcp.config import get_config
    return Path(get_config()["game_data_dir"])


def find_official_sample_uasset(data_root: Path, cli_sample: str = "") -> Path | None:
    if cli_sample and Path(cli_sample).is_file():
        return Path(cli_sample)
    for p in data_root.glob("w*/ugc/mods/*/assets/obj/*.uasset"):
        try:
            if p.stat().st_size > 0 and p.stat().st_size < 8 * 1024 * 1024:
                with zipfile.ZipFile(p) as z:
                    if any(f.flag_bits & 1 for f in z.infolist()):
                        return p
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 掩码字节签名（屏蔽 RIP 相对 disp32 与 call/jmp rel32 / movabs imm64，抗段重排）
# ---------------------------------------------------------------------------
def build_masked_pattern(pe: PE, rva: int, budget: int = 72) -> str:
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
    from capstone.x86_const import X86_OP_MEM, X86_REG_RIP

    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    lo, hi = pe.find_fn(rva)
    off = pe.r2o(rva)
    if off is None:
        raise ValueError(f"RVA {hex(rva)} 不在任何节内")
    code = pe.data[off:off + budget * 2]
    out_bytes: list[str] = []
    total = 0
    for ins in md.disasm(code, rva):
        if ins.address < lo or ins.address >= hi:
            break
        b = bytearray(ins.bytes)
        mask_idx = set()
        for op in ins.operands:
            if getattr(op, "type", None) == X86_OP_MEM and getattr(op, "mem", None) is not None:
                if op.mem.base == X86_REG_RIP and ins.disp_size:
                    mask_idx.update(range(ins.disp_offset, ins.disp_offset + ins.disp_size))
        if ins.mnemonic in ("call", "jmp") or ins.mnemonic.startswith("j"):
            if ins.imm_size and ins.imm_size >= 4:
                mask_idx.update(range(len(b) - ins.imm_size, len(b)))
        for i in mask_idx:
            if 0 <= i < len(b):
                b[i] = 0
        for i, val in enumerate(ins.bytes):
            out_bytes.append("??" if i in mask_idx else f"{val:02x}")
        total += len(b)
        if total >= budget:
            break
    return " ".join(out_bytes)


def compile_pattern(pat_str: str) -> tuple[bytes, bytes]:
    toks = pat_str.split()
    vals = bytearray(0 if t == "??" else int(t, 16) for t in toks)
    mask = bytearray(0 if t == "??" else 0xFF for t in toks)
    return bytes(vals), bytes(mask)


def find_pattern_in_text(pe: PE, pat_str: str) -> list[int]:
    vals, mask = compile_pattern(pat_str)
    n = len(vals)
    if n == 0:
        return []
    # 找首个非通配字节锚点做快速定位
    anchor_i = next((i for i, m in enumerate(mask) if m == 0xFF), 0)
    anchor_byte = bytes([vals[anchor_i]])
    tdata = pe.tdata
    res = []
    pos = 0
    limit = len(tdata) - n
    while pos <= limit:
        i = tdata.find(anchor_byte, pos)
        if i < 0 or i - anchor_i > limit:
            break
        start = i - anchor_i
        if start >= 0 and all((tdata[start + j] & mask[j]) == vals[j] for j in range(n)):
            res.append(pe.tva + start)
        pos = i + 1
    return res


# ---------------------------------------------------------------------------
# ZipCrypto 密码重提取（字节模式 + 官方包真解密验证）
# ---------------------------------------------------------------------------
def recover_zipcrypto_password(pe: PE, sample_uasset: Path | None, baseline_pwd: str = "") -> dict:
    tdata = pe.tdata
    # 特征：连续多次 `mov dl, <可打印字符>; lea r?c, ...; call stream_push`（中间字节宽度允许 2-10）
    hits = [(m.start(), m.group(1)[0]) for m in re.finditer(rb"\xb2([\x20-\x7e])(?=(?:\x48|\x4c)\x8d)", tdata)]
    runs = []
    cur = []
    for pos, ch in hits:
        if cur and pos - cur[-1][0] <= 24:
            cur.append((pos, ch))
        else:
            if len(cur) >= 10:
                runs.append(cur)
            cur = [(pos, ch)]
    if len(cur) >= 10:
        runs.append(cur)

    candidates: list[tuple[str, str, int]] = []  # (pwd, method, builder_fn_rva)
    for run in runs:
        first_rva = pe.tva + run[0][0]
        # 在该序列之后 90 字节内找 `lea rdx, [rip+disp32]`（48 8d 15）追加的后缀字符串
        tail_start = run[-1][0] + 2
        suffix = b""
        for m in re.finditer(rb"\x48\x8d\x15(.{4})", tdata[tail_start:tail_start + 96], re.S):
            disp_pos = tail_start + m.start()
            disp = struct.unpack_from("<i", m.group(1))[0]
            str_rva = pe.tva + disp_pos + 7 + disp
            off = pe.r2o(str_rva)
            if off is not None:
                end = pe.data.find(b"\x00", off, off + 64)
                s = pe.data[off:end if end > 0 else off + 32]
                if len(s) < 32:
                    suffix = s
                    break
        prefix = bytes(ch for _, ch in run)
        f_lo, f_hi = pe.find_fn(first_rva)
        candidates.append(((prefix + suffix).decode("latin1"), "mov_dl_stream+suffix_lea", f_lo))
        candidates.append((prefix.decode("latin1"), "mov_dl_stream_only", f_lo))

    if baseline_pwd:
        candidates.append((baseline_pwd, "baseline_password_recheck", 0))

    seen = set()
    ordered = []
    for c in candidates:
        if c[0] not in seen:
            seen.add(c[0])
            ordered.append(c)

    def try_verify(pwd: str) -> bool:
        if not sample_uasset or not pwd:
            return False
        try:
            with zipfile.ZipFile(sample_uasset) as z:
                infos = z.infolist()
                if not infos:
                    return False
                data = z.read(infos[0].filename, pwd=pwd.encode("latin1"))
                return len(data) > 0
        except Exception:
            return False

    for pwd, method, fn_rva in ordered:
        if try_verify(pwd):
            return {
                "recovered_password": pwd, "verified": True, "method": method,
                "builder_fn_range": ([hex(fn_rva), hex(pe.find_fn(fn_rva)[1])] if fn_rva else None),
                "verified_by": f"zipfile decrypt {sample_uasset.name}",
                "candidate_count": len(ordered),
            }
    return {
        "recovered_password": None, "verified": False, "method": "none_matched",
        "candidate_preview": [c[0] for c in ordered[:5]],
        "reason": "未找到能解密官方样本的候选密码（需检查官方样本路径，或密码构造函数混淆方式已变）",
    }


def collect_module_hashes(game_dir: Path) -> list[dict]:
    return [
        {"name": name, "exists": (game_dir / name).is_file(),
         "size": (game_dir / name).stat().st_size if (game_dir / name).is_file() else 0,
         "sha256": sha256_file(game_dir / name)}
        for name in TRACKED_MODULES
    ]


def collect_lua51_exports(game_dir: Path) -> dict[str, str | None]:
    lua_pe = PeRaw(game_dir / "lua51.dll")
    exps: dict[str, int] = lua_pe.exports()
    return {name: (hex(exps[name]) if name in exps else None) for name in LUA51_EXPORTS_OF_INTEREST}


def build_manifest(game_dir: Path, data_root: Path) -> dict:
    pe_cache: dict[str, PE] = {}
    anchors = []
    for mod_name, key, rva in DEFAULT_ANCHORS:
        if mod_name not in pe_cache:
            pe_cache[mod_name] = PE(str(game_dir / mod_name))
        pe = pe_cache[mod_name]
        anchors.append({
            "module": mod_name, "key": key, "baseline_rva": rva,
            "pattern": build_masked_pattern(pe, rva),
        })

    sample = find_official_sample_uasset(data_root)
    pwd_info = recover_zipcrypto_password(pe_cache.get("libSandboxGame.dll") or PE(str(game_dir / "libSandboxGame.dll")),
                                          sample, "M1N1w;,UGC_aSS5t")
    loc_lo, loc_hi, loc_anchor = locate_registration_range(game_dir)

    binding_names = []
    if BINDINGS_JSON.is_file():
        d = json.loads(BINDINGS_JSON.read_text(encoding="utf-8"))
        binding_names = sorted({p["lua_name"] for p in d.get("pairs", [])})

    return {
        "schema": 1,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "modules": collect_module_hashes(game_dir),
        "lua51_exports": collect_lua51_exports(game_dir),
        "anchors": anchors,
        "registration_func_locator": {
            "method": "string_anchor_lea_xref_max_pdata_size",
            "anchors": ["setBlockEx", "setBlockAll"],
            "baseline_range": [hex(loc_lo), hex(loc_hi)],
            "matched_anchor": loc_anchor,
        },
        "zipcrypto_password_baseline": pwd_info.get("recovered_password") or "M1N1w;,UGC_aSS5t",
        "lua_binding_names_baseline": binding_names,
        "slot_kb_path": "minworld_mcp/resources/slot_semantics.json",
    }


def run_rebase(game_dir: Path, data_root: Path, sample_arg: str, apply: bool, update_manifest: bool) -> dict:
    if not MANIFEST_PATH.is_file():
        raise SystemExit(f"缺少基线 {MANIFEST_PATH}，先运行: python tools/version_rebase.py init-baseline")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    cur_mods = {m["name"]: m for m in collect_module_hashes(game_dir)}
    mod_diff = []
    for m in manifest["modules"]:
        cur = cur_mods.get(m["name"], {})
        changed = cur.get("sha256") != m.get("sha256")
        mod_diff.append({"name": m["name"], "changed": changed,
                         "baseline_sha256": m.get("sha256"), "current_sha256": cur.get("sha256")})

    pe_cache: dict[str, PE] = {}
    anchor_results = {}
    for a in manifest["anchors"]:
        mod_name = a["module"]
        if mod_name not in pe_cache:
            pe_cache[mod_name] = PE(str(game_dir / mod_name))
        pe = pe_cache[mod_name]
        old_rva = a["baseline_rva"]
        pat = a["pattern"]
        vals, mask = compile_pattern(pat)
        off = pe.r2o(old_rva)
        old_raw = pe.data[off:off + len(vals)] if off is not None else b""
        matches_old = len(old_raw) == len(vals) and all((old_raw[j] & mask[j]) == vals[j] for j in range(len(vals)))
        if matches_old:
            anchor_results[a["key"]] = {"module": mod_name, "old_rva": hex(old_rva), "new_rva": hex(old_rva),
                                        "status": "unchanged_at_rva"}
        else:
            cands = find_pattern_in_text(pe, pat)
            status = ("relocated_unique" if len(cands) == 1 else
                      ("ambiguous_candidates" if len(cands) > 1 else "signature_drifted"))
            anchor_results[a["key"]] = {
                "module": mod_name, "old_rva": hex(old_rva),
                "new_rva": (hex(cands[0]) if len(cands) == 1 else None),
                "status": status, "candidate_count": len(cands),
                "candidates_preview": [hex(c) for c in cands[:8]],
            }

    # ZipCrypto 密码：真重提 + 官方包验证
    sample = find_official_sample_uasset(data_root, sample_arg)
    sb = pe_cache.get("libSandboxGame.dll") or PE(str(game_dir / "libSandboxGame.dll"))
    pe_cache["libSandboxGame.dll"] = sb
    zip_info = recover_zipcrypto_password(sb, sample, manifest.get("zipcrypto_password_baseline", ""))
    if sample:
        zip_info["sample_uasset"] = str(sample)

    # Lua<->C 绑定：自动定位注册函数并重提（不直接污染主表，先写 rebase_out）
    reg_lo, reg_hi, anchor_str = locate_registration_range(game_dir)
    main_pe, pairs = extract_bindings(game_dir, reg_lo, reg_hi)
    annotate(main_pe, pairs)
    out_dir = REPO_ROOT / "runtime" / "rebase_out"
    jp, _, _ = write_outputs(out_dir / "lua_bindings", pairs)

    cur_names = {p["lua_name"] for p in pairs}
    base_names = set(manifest.get("lua_binding_names_baseline") or [])
    removed_names = sorted(base_names - cur_names)
    added_names = sorted(cur_names - base_names)

    key_lua_names = sorted(set(NOTE_OVERRIDES.keys()) | {
        "setBlockEx", "setBlockAll", "setBlockAir", "destroyBlock", "getBlockID", "getBlockData",
    })
    hv_rvas: dict[str, list[str]] = {}
    for ln in key_lua_names:
        rvas = sorted({p["c_func_rva"] for p in pairs if p["lua_name"] == ln and p.get("kind") == "func"})
        if rvas:
            hv_rvas[ln] = rvas

    if apply:
        write_outputs(REPO_ROOT / "runtime" / "lua_bindings", pairs)

    # lua51 导出符号（跨版本按名解析）
    cur_exports = collect_lua51_exports(game_dir)
    missing_exports = [k for k, v in cur_exports.items() if v is None]

    # 槽位知识库摘要
    slot_kb = json.loads(SLOT_KB_PATH.read_text(encoding="utf-8")) if SLOT_KB_PATH.is_file() else {}
    slots_summary = [{"class": s["class"], "slot": s["slot"], "signature": s.get("signature"), "status": s.get("status")}
                     for s in slot_kb.get("vetted_slots", [])]

    manual_items = [k for k, v in anchor_results.items() if v["status"] in ("signature_drifted", "ambiguous_candidates")]
    rebuild_bridge = any(d["changed"] for d in mod_diff if d["name"] in ("lua51.dll", "luajit.dll", "libSandboxGame.dll"))
    if not any(d["changed"] for d in mod_diff):
        verdict = "no_module_change"
    elif not removed_names and zip_info["verified"] and not manual_items:
        verdict = "auto_rebase_ready_review_and_smoke_test"
    else:
        verdict = "manual_attention_required"

    next_actions = []
    if removed_names:
        next_actions.append(f"有 {len(removed_names)} 个 Lua C 绑定名字在新版消失（见 lua_bindings.removed_names），必须检查业务 Lua 调用")
    for key in manual_items:
        next_actions.append(f"函数锚点 {key} 掩码签名未唯一定位（{anchor_results[key]['status']}），需用字符串 xref / tools/pe_xref.py 手工重定位并更新 docs/function_links_registry.md")
    next_actions += [
        "对照报告中的 lua51_exports、high_value_current_rvas 与函数新 RVA，更新 docs/function_links_registry.md 与 docs/high_value_knowledge.md 的地址表（密码/包格式/栈参数语义若未变可保留）",
        f"虚表槽重核（游戏开图且桥在线后）：python tools/vtable_disasm.py \"{game_dir / 'libSandboxGame.dll'}\" World --slots 85,128 --json，再跑 python -c \"from minworld_mcp import slot_policy; print(slot_policy.check())\"",
        "更新 mw_bridge.dll 内绑定偏移（若 rebuild_mw_bridge_recommended=true，重编 mw_bridge.cpp 并重新注入）后，做只读冒烟测试：Lua 1+1 回读、官方包解密、GetModelZipFileResType 官方包返回 2，再开放写操作",
    ]
    if not apply:
        next_actions.insert(0, f"核对重提绑定无误后可执行 `python tools/version_rebase.py rebase --apply` 将 {jp} 写回 runtime/lua_bindings.*，或加 --update-manifest 刷新基线")

    # S2 联动：版本漂移（verdict != no_module_change）→ 级联路由状态衰减 + α 提升。
    # route_learner 纯 stdlib（零 numpy），system python 可安全执行；失败绝不阻塞重算。
    cascade_decay_info: dict = {"ok": False, "skipped": "verdict=no_module_change"}
    if verdict != "no_module_change":
        try:
            sys.path.insert(0, str(REPO_ROOT))
            from minworld_mcp import route_learner as _rl
            cascade_decay_info = _rl.cascade_decay(
                reason=f"version_rebase verdict={verdict}")
        except Exception as e:  # 路由联动失败只记录，不影响重算主链
            cascade_decay_info = {"ok": False, "error": str(e)}

    # EV-CACHE-1 联动：版本漂移 → 形状键计划缓存整表失效（骨架分布可能漂移；
    # 保守但自愈——缓存一个会话内自然回填）。plan_cache.invalidate 纯 stdlib，
    # system python 可安全执行；失败绝不阻塞重算。
    plan_cache_info: dict = {"ok": False, "skipped": "verdict=no_module_change"}
    if verdict != "no_module_change":
        try:
            sys.path.insert(0, str(REPO_ROOT))
            from minworld_mcp import plan_cache as _pc
            plan_cache_info = _pc.invalidate(reason=f"version_rebase verdict={verdict}")
        except Exception as e:
            plan_cache_info = {"ok": False, "error": str(e)}

    report = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "baseline_created_at": manifest.get("created_at"),
        "game_dir": str(game_dir),
        "modules": mod_diff,
        "lua51_exports": {"current": cur_exports, "missing": missing_exports,
                          "baseline": manifest.get("lua51_exports", {})},
        "zipcrypto": zip_info,
        "lua_bindings": {
            "reg_func_range": [hex(reg_lo), hex(reg_hi)], "locator_anchor": anchor_str,
            "count_new": len(pairs), "count_unique_names": len(cur_names),
            "baseline_unique_names": len(base_names),
            "removed_count": len(removed_names), "removed_names": removed_names[:100],
            "added_count": len(added_names), "added_names_sample": added_names[:20],
            "high_value_current_rvas": hv_rvas,
            "out_json": str(jp), "applied_to_main": apply,
        },
        "anchors": anchor_results,
        "slots_kb": {"vetted_slots": slots_summary, "module": slot_kb.get("module")},
        "rebuild_mw_bridge_recommended": rebuild_bridge,
        "cascade_router_decay": cascade_decay_info,
        "plan_cache_invalidate": plan_cache_info,
        "verdict": verdict,
        "next_actions": next_actions,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if update_manifest:
        new_m = build_manifest(game_dir, data_root)
        MANIFEST_PATH.write_text(json.dumps(new_m, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="rebase", choices=["init-baseline", "rebase"])
    ap.add_argument("--game-dir", default="")
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--sample-uasset", default="")
    ap.add_argument("--apply", action="store_true", help="将重提的绑定写回 runtime/lua_bindings.*")
    ap.add_argument("--update-manifest", action="store_true", help="重算后把新 RVA/哈希写回基线 manifest")
    args = ap.parse_args()

    game_dir = find_game_dir(args.game_dir)
    data_root = data_root_dir(args.data_dir)
    print(f"[version_rebase] game_dir={game_dir}")
    print(f"[version_rebase] data_dir={data_root}")

    if args.command == "init-baseline":
        m = build_manifest(game_dir, data_root)
        MANIFEST_PATH.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入基线 {MANIFEST_PATH}（{len(m['anchors'])} 个函数锚点，{len(m['lua_binding_names_baseline'])} 个绑定名）")
        return 0

    r = run_rebase(game_dir, data_root, args.sample_uasset, args.apply, args.update_manifest)
    print(f"verdict = {r['verdict']}")
    if r.get("cascade_router_decay", {}).get("ok"):
        d = r["cascade_router_decay"]
        print(f"cascade router decay: arms={d['decayed_arms']} alpha={d['alpha']}（漂移期探索预算已提升）")
    if r.get("plan_cache_invalidate", {}).get("ok"):
        print(f"plan cache invalidated: cleared={r['plan_cache_invalidate']['cleared']}（形状键缓存已整表失效，会话内自然回填）")
    print(f"ZipCrypto password: verified={r['zipcrypto']['verified']} value={r['zipcrypto'].get('recovered_password')!r} method={r['zipcrypto']['method']}")
    print(f"Lua bindings: reg={r['lua_bindings']['reg_func_range']} count={r['lua_bindings']['count_new']} removed={r['lua_bindings']['removed_count']} added={r['lua_bindings']['added_count']}")
    for k, v in r["anchors"].items():
        print(f"  anchor {k:30s} {v['status']:22s} {v['old_rva']} -> {v.get('new_rva')}")
    for a in r["next_actions"]:
        print("  next:", a)
    print(f"报告: {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
