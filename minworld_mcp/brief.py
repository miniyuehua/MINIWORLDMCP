"""mw_brief：一次调用的决策证据包（T0 观测层，只读、无 confirm）。

设计目的（证据先行纪律）：
  AI 在做任何层级升级 / 方案选择 / 排错决策前，必须先取本快照作为实际证据，
  禁止凭推测跳层或盲调。本函数聚合全部只读态势源，目标开销 < 300ms、
  返回体 < ~400 tokens（超出部分截断，只留关键字段）。

聚合源（每节独立容错，缺失标记 unavailable）：
  bridge   : 原生桥 v2.7.8 健康（lua_state / tid 绑定 / ui_timeouts）
  game     : 游戏进程 / 窗口 / IL 权限 / Lua 桥在线
  route_c  : 进度台账（current_focus、未决义务、证据计数、最近证据）
  assets   : 资产登记表条目数（模型导入缓存）
  audit    : 最近失败的工具调用（证据：哪里在报错）
  skills   : 可用技能配方索引（docs/skills/index.json）
  tiers    : 分层模型与升级规则摘要（指向 docs/skills/README.md）
"""
from __future__ import annotations

import json
import time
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
    "T3-offline": "离线反汇编/重算：tools/version_rebase.py + docs/version_rebase_playbook.md；未公开资产总册（打包密码/绑定/槽位/内部 API 参数，版本漂移重算必读）见 docs/high_value_knowledge.md；不碰游戏进程",
    "upgrade_rule": "逐级升级 T0→T1→T2→T3；每次升级必须在 reason 中引用实际证据；禁止跨层盲调",
}

# 路由参考常数（2027-01-01 真机实测，桥 v2.7.7；详见 docs/skills/README.md 路由表）
_ROUTE_METRICS = {
    "http_roundtrip_ms": 11.2,
    "cpp_batch_1000_blocks_ms": 31.2,
    "cpp_single_block_ms": 10.4,
    "batch_vs_single_speedup": "334x（决定变量是往返次数，不是执行层语言）",
    "lua_exec_ns_per_op": 22,
    "rule": "大批量高频写→C++批量；胶水/探索→Lua(session/batch 摊薄往返)；界面卡点→T2；未封装→T3",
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


_MAP_PROBE_LUA = (
    "return (function() local e=(IsUGCEditMode and IsUGCEditMode()) or false; "
    "local m=false; local w='0'; local cw='0'; local wt=nil; local px,py,pz=nil,nil,nil; "
    "pcall(function() m=(UGCGetInst('UGCMapResourceMgr'):GetCurMap()~=nil) end); "
    "pcall(function() w=tostring(Service.World:GetWorldId(nil)) end); "
    "pcall(function() cw=tostring(WorldArchiveMgr and WorldArchiveMgr:getCurWorldId() or '0') end); "
    "pcall(function() local n=tonumber(cw); if n and n>0 then local d=WorldArchiveMgr:getMyWorldList():findWorldDesc(n); if d then wt=tostring(d.worldtype) end end end); "
    "pcall(function() local A=package.loaded['luascript.ugc.framework.services.Actor']; "
    "local uin=(WorldArchiveMgr and WorldArchiveMgr.getMyWorldList and nil); "
    "local P=package.loaded['luascript.ugc.framework.services.trigger.Player']; "
    "local u=(P and P.GetHostUin and P:GetHostUin()) or nil; "
    "if A and u then local _,x,y,z=nil,A:GetPosition(u); px,py,pz=tonumber(x),tonumber(y),tonumber(z) end end); "
    "return JSON:encode({edit=e, map=m, world_id=w, cur_world=cw, world_type=wt, "
    "player_pos=(px and {px,py,pz} or nil)}) end)()"
)


def _map_state() -> dict[str, Any]:
    """地图业务上下文就绪态（EV-BRIEF-MAP，2027-01-02 假就绪事故修复）。

    事故：桥 lua_state=true 只说明捕获到某个 lua_State（登录 UI 也有），
    旧证据包全绿但 Service.World:GetWorldId 返回 0，业务 API 全部空转，
    诱导调用方误判"API 线路失效"并回落 UI。本节显式区分三层：桥在线 / Lua 可执行 / 地图上下文就绪。
    """
    from . import native_bridge
    h = native_bridge.health(timeout=1.0)
    if not h.get("reachable"):
        return {"bridge_online": False, "in_map": None,
                "note": "桥不在线，无法探测地图态（先 ensure_bridge_on_pid）"}
    try:
        val = None
        last_err = ""
        # 进图瞬间主线程忙于加载资源，单次 0.9s 探针可能超时（EV-BOOT-FAST-2）；重试一次再判定
        for attempt in range(2):
            r = native_bridge.lua(_MAP_PROBE_LUA, timeout_ms=1500, http_timeout=3.5)
            if r.get("ok"):
                val = (r.get("results") or [None])[0]
                break
            last_err = str(r.get("error"))[:120]
            if attempt == 0:
                time.sleep(0.4)
        if isinstance(val, str):
            val = json.loads(val)
        if isinstance(val, dict):
            in_map = bool(val.get("edit")) and bool(val.get("map"))
            wt = val.get("world_type")
            ppos = val.get("player_pos")
            cur_w = str(val.get("cur_world") or val.get("world_id") or "0")
            warn = None if in_map else (
                "Lua 可执行但不在地图内：世界/对象/模型 API 拿到的是空上下文，先 session_bootstrap.ensure_logged_in_map 进图"
                if not bool(val.get("map")) else
                "玩法态（IsUGCEditMode=false）：GO:CreatePrefabInstObject 挂载可成功（sub=1）但玩法态不渲染自由对象，可见性验证须在 UGC 编辑器画布进行")
            out = {"bridge_online": True, "in_map": in_map,
                   "world_id": str(val.get("world_id") or "0"),
                   "cur_world": cur_w,
                   "edit_mode": bool(val.get("edit")), "cur_map": bool(val.get("map"))}
            if wt is not None:
                out["world_type"] = wt
            if ppos:
                out["player_pos"] = ppos
                out["insert_verify_rule"] = "模型插入验证必须落在 player_pos 周边（面前 2.5 格或脚下），禁止沿用编辑态高空坐标"
            out["warn"] = warn
            return out
        return {"bridge_online": True, "in_map": None, "note": f"probe failed: {last_err}"}
    except Exception as e:  # noqa: BLE001
        return {"bridge_online": True, "in_map": None, "note": f"probe error: {e}"}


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


def _routing(window: int = 200) -> dict[str, Any]:
    """Route health self-check: recent tool usage distribution + collapse signals.

    目的：防止路由机制建立后被闲置（注意力腐化）。让"没用起来"自己报警，
    而不是靠提醒文字。反 MoE 塌缩：同一个专家被连续过载调用时显式警告。
    """
    counts: dict[str, int] = {}
    seq: list[str] = []
    if AUDIT_PATH.exists():
        data = AUDIT_PATH.read_bytes()[-512 * 1024:].decode("utf-8", "replace")
        for line in data.splitlines()[-window:]:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            name = rec.get("tool")
            if name:
                counts[name] = counts.get(name, 0) + 1
                seq.append(name)
    # 塌缩信号 1：同工具最长连续 run
    longest_run, cur = 0, 0
    for i, n in enumerate(seq):
        cur = cur + 1 if i and n == seq[i - 1] else 1
        longest_run = max(longest_run, cur)
    warnings: list[str] = []
    if longest_run > 15:
        hot = max(counts, key=counts.get) if counts else "?"
        warnings.append(f"同一工具连续调用 {longest_run} 次（疑似 {hot}）：检查是否该批量/换通道")
    lua_cnt = counts.get("mw_lua_exec", 0)
    if lua_cnt >= 10 and counts.get("mw_native_batch", 0) == 0 and counts.get("mw_native_session", 0) == 0:
        warnings.append(f"mw_lua_exec 调用 {lua_cnt} 次且无 batch/session：多步 Lua 应合并减少往返")
    # 学习型路由：经验账本反哺的建议（冷启动自动回落静态表）
    try:
        from . import route_learner
        suggestions = route_learner.suggest_for_recent()
        ledger_stats = route_learner.stats()
        cascade = route_learner.cascade_stats()
    except Exception:
        suggestions, ledger_stats = [], {"total_samples": 0, "intents": {}}
        cascade = {"error": "route_learner unavailable"}
    # EV-CACHE-1：形状键计划缓存账本（命中率/失效事件自报，防缓存闲置或被遗忘）
    try:
        from . import plan_cache
        plan_cache_stats = plan_cache.stats()
    except Exception:
        plan_cache_stats = {"error": "plan_cache unavailable"}
    return {
        "metrics": _ROUTE_METRICS,
        "recent_window": len(seq),
        "tool_distribution": dict(sorted(counts.items(), key=lambda kv: -kv[1])[:12]),
        "longest_same_tool_run": longest_run,
        "collapse_warnings": warnings,
        "suggestions": suggestions,
        "experience": ledger_stats,
        "cascade": cascade,
        "plan_cache": plan_cache_stats,
        "table": "docs/skills/README.md #路由表",
    }


def _build_semantics() -> dict[str, Any]:
    """自然语言建造意图 → 8 类封闭词表描述符映射（EV-EXAM-1 缺口②③修复）。

    冷 agent 考试实证：语义层发现率 0%（考生全程用原语手摆）。本节把「任务描述符」
    从 docstring 深处提到 mw_brief 表面，作为自然语言→结构化任务的翻译表。"""
    return {
        "entry": "mw_plan_student(task_type=<类型>, params={...}) → 草案 → mw_plan(execute, confirm=True)",
        "why": "结构化建造优先走语义层：毫秒级提案、批量合并吃 RTT 税、verify_blocks 回读验证、幂等重放；"
               "原语手摆（mw_block_place_blocks）仅适用于零散单点修补",
        "task_types": {
            "wall": {"语义": "沿轴矩形墙", "params": {"origin": "[x,y,z] 最小角", "axis": "x|z",
                     "length": "int 格", "height": "int 格", "thickness": "int 格", "blockid": "int"}},
            "platform": {"语义": "水平平板（厚 1）", "params": {"origin": "[x,y,z]",
                         "dx": "int 格", "dz": "int 格", "blockid": "int"}},
            "box_fill": {"语义": "实心长方体", "params": {"origin": "[x,y,z]", "dx": "int", "dy": "int",
                         "dz": "int", "blockid": "int"}},
            "shell_box": {"语义": "空心盒体（外壳）", "params": {"origin": "[x,y,z]", "dx": "int",
                          "dy": "int", "dz": "int", "blockid": "int"}},
            "cleanup_region": {"语义": "区域清为空气", "params": {"origin": "[x,y,z]",
                               "dx": "int", "dy": "int", "dz": "int"}},
            "pillar_row": {"语义": "沿 +x 的柱阵：count 根渐高柱，起点间隔 gap 格", "params":
                           {"origin": "[x,y,z]", "count": "int", "gap": "int", "height": "int", "blockid": "int"}},
            "tower": {"语义": "单根实心塔柱", "params": {"origin": "[x,y,z]", "height": "int", "blockid": "int"}},
            "stair_row": {"语义": "沿 +x 的阶梯：count 级，第 i 级高 (i+1) 的实心柱，起点间隔 gap 格"
                          "（如 3 级 gap=1 → (40,7,40) 高1、(41,7,40) 高2、(42,7,40) 高3）",
                          "params": {"origin": "[x,y,z]", "count": "int", "gap": "int", "blockid": "int"}},
        },
        "note": "pillar_row/stair_row 当前实现固定沿 +x 方向；params 键名以此表为准（与训练分布精确一致）",
    }


def build_brief() -> dict[str, Any]:
    """Assemble the one-call evidence snapshot (all sections fault-tolerant)."""
    out: dict[str, Any] = {
        "ok": True,
        "bridge": _section(_bridge),
        "game": _section(_game),
        "map_state": _section(_map_state),
        "route_c": _section(_route_c),
        "assets": _section(_assets),
        "audit": _section(_audit_tail),
        "routing": _section(_routing),
        "build_semantics": _section(_build_semantics),
        "skills": _section(_skills),
        "tiers": _TIER_SUMMARY,
        "next": ["先读 tiers 与 route_c.open_obligations；升级层级必须在 reason 里引用本快照字段作为证据"],
    }
    return out
