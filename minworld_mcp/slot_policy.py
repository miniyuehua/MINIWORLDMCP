"""slot_policy.py — 槽语义知识库 + 启动体检 / 版本漂移自愈提示。

知识库位于 resources/slot_semantics.json（随包分发），与桥 DLL 内的
kVettedSlots/kForbiddenRvas 准入护栏互为镜像：
  - 离线侧记录已验证槽的签名、参数编码、真机验证记录与探针白名单；
  - 在线侧经 GET /slot_policy、GET /rtti?name=World 核对桥版本与槽位是否漂移，
    发现版本更新时给出明确的重核命令，而不是盲目直调。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import native_bridge

KB_PATH = Path(__file__).resolve().parent / "resources" / "slot_semantics.json"


def load_kb() -> dict[str, Any]:
    return json.loads(KB_PATH.read_text(encoding="utf-8"))


def vetted_set(kb: dict[str, Any] | None = None) -> set[str]:
    kb = kb or load_kb()
    return {f"{s['class']}:{s['slot']}" for s in kb["vetted_slots"]}


def check(bridge_policy: dict[str, Any] | None = None, rtti: dict[str, Any] | None = None) -> dict[str, Any]:
    """核对知识库与在线桥的准入策略、World RTTI 槽数量；返回体检结论与自愈建议。"""
    kb = load_kb()
    want = vetted_set(kb)
    policy = bridge_policy if bridge_policy is not None else native_bridge.slot_policy()
    live = {f"{v['class']}:{v['slot']}" for v in policy.get("vetted", [])}
    issues: list[str] = []
    if not policy.get("ok"):
        issues.append("桥不支持 /slot_policy（版本 < 2.7.6），需重编译注入 DLL")
    elif want - live:
        issues.append(f"桥白名单缺少知识库条目: {sorted(want - live)}")
    if policy.get("allow_unvetted"):
        issues.append("callv_unvetted 已开启：未验证槽可被直调，存在崩游戏风险")
    rt = rtti if rtti is not None else native_bridge.rtti(name="World")
    funcs = 0
    if rt.get("ok"):
        vts = rt.get("vtables") or []
        funcs = max((v.get("funcs", 0) for v in vts), default=0)
        if funcs < 130:
            issues.append(f"World 主虚表仅 {funcs} 槽（期望 >=130），疑似版本重排，需重跑 tools/vtable_disasm.py")
    else:
        issues.append("World RTTI 查询失败，无法核对槽位；确认游戏已开图且桥在线")
    return {
        "ok": not issues,
        "kb_updated": kb.get("updated"),
        "kb_vetted": sorted(want),
        "bridge_vetted": sorted(live),
        "bridge_version": policy.get("version"),
        "forbidden_rvas": policy.get("forbidden_rvas", []),
        "world_vtable_slots": funcs if rt.get("ok") else None,
        "issues": issues,
        "self_heal": [] if not issues else [
            "python tools/extract_lua_bindings.py <game_dir> && git diff runtime/lua_bindings.csv",
            "python tools/vtable_disasm.py <game_dir> World 核对槽 85/128",
            "复核实机写回闭环后再更新 resources/slot_semantics.json",
        ],
    }
