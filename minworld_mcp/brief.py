"""mw_brief：一次调用的决策证据包（T0 观测层，只读、无 confirm）。

设计目的（证据先行纪律）：
  AI 在做任何层级升级 / 方案选择 / 排错决策前，必须先取本快照作为实际证据，
  禁止凭推测跳层或盲调。本函数聚合全部只读态势源，目标开销 < 300ms、
  返回体 < ~400 tokens（超出部分截断，只留关键字段）。

聚合源（每节独立容错，缺失标记 unavailable）：
  bridge   : 原生桥 v2.7.7 健康（lua_state / tid 绑定 / ui_timeouts）
  game     : 游戏进程 / 窗口 / IL 权限 / Lua 桥在线
  route_c  : 进度台账（current_focus、未决义务、证据计数、最近证据）
  assets   : 资产登记表条目数（模型导入缓存）
  audit    : 最近失败的工具调用（证据：哪里在报错）
  skills   : 可用技能配方索引（docs/skills/index.json）
  tiers    : 分层模型与升级规则摘要（指向 docs/skills/README.md）
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = REPO_ROOT / "runtime"
SKILLS_INDEX = REPO_ROOT / "docs" / "skills" / "index.json"
AUDIT_PATH = RUNTIME_DIR / "logs" / "audit.jsonl"

_TIER_SUMMARY = {
    "T0": "观测（只读）：mw_brief / mw_ping / mw_game_status / mw_native_status / mw_ui_screenshot",
    "T1": "主链纯 API：方块 / 模型导入 / 会话 / 地图 / scene_commit —— 默认所有业务走这里",
    "T2": "应急 UI 备选：mw_ui_tree_probe(只读) → mw_ui_fallback(confirm+reason)；仅 T1 失效/超时后",
    "T3": "深层原生：mw_native_callv / mw_native_probe(confirm+reason)；仅 T1+T2 均无法达成且有证据",
    "T3-offline": "离线反汇编/重算：tools/version_rebase.py + docs/version_rebase_playbook.md；不碰游戏进程",
    "upgrade_rule": "逐级升级 T0→T1→T2→T3；每次升级必须在 reason 中引用实际证据；禁止跨层盲调",
}


def _section(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Exception as e:
        return {"unavailable": True, "error": f"{type(e).__name__}: {e}"}


def _bridge() -> dict[str, Any]:
    from . import native_bridge
    st = native_bridge.status()
    b = st.get("bridge", st)
    keys = ("version", "lua_state", "lua_tid", "hwnd_tid", "ui_timeouts", "pid")
    out = {k: b.get(k) for k in keys if k in b}
    out["online"] = bool(b.get("lua_state"))
    return out


def _game() -> dict[str, Any]:
    from . import launcher
    st = launcher.game_status()
    gp = (st.get("game_processes") or [{}])[0] if st.get("game_processes") else {}
    return {
        "game_running": st.get("game_running"),
        "pid": gp.get("pid") or st.get("game_window_hwnd"),
        "hwnd": st.get("game_window_hwnd"),
        "high_integrity": st.get("game_high_integrity"),
        "lua_bridge_online": st.get("lua_bridge_online"),
        "uac_prompt_visible": st.get("uac_prompt_visible"),
    }


def _route_c(max_open: int = 8) -> dict[str, Any]:
    from . import progress_ledger
    d = progress_ledger.load()
    obls = [o for o in d.get("obligations", []) if o.get("status") != "closed"]
    ev = d.get("evidence", [])
    return {
        "current_focus": (d.get("current_focus") or "")[:160],
        "open_obligations": [{"id": o.get("obligation_id"), "subject": o.get("subject")}
                             for o in obls[:max_open]],
        "open_count": len(obls),
        "evidence_count": len(ev),
        "recent_evidence": [{"id": e.get("id"), "claim": str(e.get("claim", ""))[:80]}
                            for e in ev[-3:]],
    }


def _assets() -> dict[str, Any]:
    from . import asset_registry
    items = asset_registry.entries()
    return {"count": len(items), "keys": [i.get("key") for i in items[:10]]}


def _audit_tail(max_failed: int = 6, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    if not AUDIT_PATH.exists():
        return {"failed_recent": []}
    data = AUDIT_PATH.read_bytes()[-max_bytes:]
    failed: list[dict[str, Any]] = []
    for line in data.decode("utf-8", "replace").splitlines()[::-1]:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("ok") is False or rec.get("isError"):
            failed.append({"tool": rec.get("tool"), "ts": rec.get("ts"),
                           "detail": rec.get("detail")})
            if len(failed) >= max_failed:
                break
    return {"failed_recent": failed}


def _skills() -> dict[str, Any]:
    if SKILLS_INDEX.exists():
        idx = json.loads(SKILLS_INDEX.read_text(encoding="utf-8"))
        return {"count": len(idx), "skills": idx}
    return {"count": 0, "skills": [], "note": "docs/skills/index.json 不存在"}


def build_brief() -> dict[str, Any]:
    """Assemble the one-call evidence snapshot (all sections fault-tolerant)."""
    out: dict[str, Any] = {
        "ok": True,
        "bridge": _section(_bridge),
        "game": _section(_game),
        "route_c": _section(_route_c),
        "assets": _section(_assets),
        "audit": _section(_audit_tail),
        "skills": _section(_skills),
        "tiers": _TIER_SUMMARY,
        "next": ["先读 tiers 与 route_c.open_obligations；升级层级必须在 reason 里引用本快照字段作为证据"],
    }
    return out
