"""b 路线：运行时动态工具暴露（按任务强度裁剪 MCP 工具面）。

对照三方案（2027-01-01 讨论定案）：
  a) env profile 启动时裁剪（最稳但需重启）
  b) 本模块：运行中真实增删工具（最灵活；客户端下次 tools/list 可见变更）
  c) 全量保留只压描述（最简单）

实现（官方 python-sdk 原生能力）：
  - 启动后首次调用时快照全部 Tool 对象（含完整描述），作为还原基准；
  - apply(profile) 直接增删 FastMCP 工具管理器内的工具；
  - compact 档额外做描述压缩（model_copy 换一行短描述，省 token）；
  - `mw_toolset` 自身永不被移除，保证随时可切回 full。

已知边界（诚实披露）：本 SDK 版本不发 notifications/tools/list_changed，
客户端在下次 tools/list 才看到新暴露面 —— 对"按会话列工具"的客户端
等价于 a 方案语义；对常驻列表的客户端需要 AI 主动调用 mw_toolset 并
在返回体里看到新计数。
"""
from __future__ import annotations

import re
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools.base import Tool

TOOLSET_SELF = "mw_toolset"

# 各档位工具面（不含 full；full 恒为全部）
PROFILES: dict[str, dict[str, Any]] = {
    "compact": {
        "purpose": "轻量任务：观察/小修小补/查状态，最小 token 暴露面",
        "tools": [
            "mw_brief", "mw_ping", "mw_game_status", "mw_game_state",
            "mw_lua_exec", "mw_model_import", "mw_block_place_blocks",
            "mw_block_remove_blocks", "mw_block_get", "mw_scene_commit",
            "mw_job_status", "mw_open_map", "mw_game_launch", "mw_official_tool",
            "mw_asset_registry", "mw_ui_screenshot", "mw_mcp_audit_log", "mw_plan",
            "mw_plan_student",
        ],
        "trim_descriptions": True,
    },
    "build": {
        "purpose": "建图/建造任务：compact 全集 + 批量方块、模型维护、持久 Lua 会话",
        "tools": None,  # compact ∪ build_extra，见 _resolve
        "extra": [
            "mw_model_set", "mw_model_recover", "mw_model_local_remove",
            "mw_native_block_write", "mw_native_batch", "mw_native_session",
            "mw_native_wait", "mw_native_config", "mw_local_maps",
            "mw_spawn_prefab", "mw_player_get_pos", "mw_player_teleport",
            "mw_probe_environment", "mw_notify", "mw_get_config", "mw_update_config",
        ],
        "trim_descriptions": False,
    },
    "debug": {
        "purpose": "排错/逆向诊断：T0 全集 + Lua 会话 + T2/T3 门控层（业务模型/场景工具让位）",
        "tools": [
            "mw_brief", "mw_ping", "mw_game_status", "mw_game_state",
            "mw_lua_exec", "mw_native_session", "mw_native_batch", "mw_native_wait",
            "mw_native_status", "mw_native_config", "mw_native_rtti",
            "mw_native_slot_policy", "mw_ui_screenshot", "mw_ui_tree_probe",
            "mw_ui_fallback", "mw_native_callv", "mw_native_probe",
            "mw_mcp_audit_log", "mw_get_config", "mw_update_config",
            "mw_probe_environment", "mw_official_tool",
        ],
        "trim_descriptions": False,
    },
}

# 永久保留（任何档位都存在）
ALWAYS_EXPOSED = (TOOLSET_SELF, "mw_brief")

_snapshots: dict[str, Tool] = {}
_initialized = False


def _snapshot(mcp: FastMCP) -> None:
    global _initialized
    for t in mcp._tool_manager.list_tools():
        _snapshots[t.name] = t
    _initialized = True


def _resolve(name: str, all_names: set[str]) -> set[str]:
    if name == "full":
        return all_names
    prof = PROFILES[name]
    base = set(prof.get("tools") or [])
    extra = set(prof.get("extra") or [])
    if extra:
        compact = set(PROFILES["compact"]["tools"])
        base |= (compact & all_names)  # build 档继承 compact 基集
        base |= extra
    base |= set(ALWAYS_EXPOSED)
    return base & all_names


def _trimmed(tool: Tool) -> Tool:
    """mcpfabric 式描述压缩：取第一句（到句号/换行前），上限 80 字符。"""
    desc = tool.description or ""
    first = re.split(r"[。\n]", desc, maxsplit=1)[0]
    if len(first) > 80:
        first = first[:77] + "…"
    return tool.model_copy(update={"description": first})


def profiles() -> dict[str, Any]:
    out: dict[str, Any] = {"full": {"purpose": "全部工具（启动默认档）"}}
    for name, prof in PROFILES.items():
        out[name] = {"purpose": prof["purpose"]}
    return out


def current(mcp: FastMCP) -> dict[str, Any]:
    if not _initialized:
        _snapshot(mcp)
    exposed = {t.name for t in mcp._tool_manager.list_tools()}
    matched = "full" if exposed == set(_snapshots) else next(
        (n for n in PROFILES if exposed == (_resolve(n, set(_snapshots)) | set(ALWAYS_EXPOSED))),
        "custom")
    return {"ok": True, "profile": matched, "count": len(exposed),
            "total_available": len(_snapshots),
            "all_names": sorted(_snapshots)}


def apply(mcp: FastMCP, profile: str) -> dict[str, Any]:
    """Switch exposed tool surface. Unknown profile -> structured refusal (no mutation)."""
    if not _initialized:
        _snapshot(mcp)
    all_names = set(_snapshots)
    if profile not in PROFILES and profile != "full":
        return {"ok": False, "error_code": "PROFILE_UNKNOWN",
                "error": f"未知档位 {profile!r}；可选：full / compact / build / debug",
                "profiles": profiles()}
    target = _resolve(profile, all_names)
    current_names = {t.name for t in mcp._tool_manager.list_tools()}
    removed = sorted(current_names - target)
    added = sorted(target - current_names)
    tm = mcp._tool_manager
    for n in removed:
        tm._tools.pop(n, None)
    # 对目标档位全量赋值（幂等）：compact 档对已暴露工具也要替换为压缩描述版本
    for n in sorted(target):
        tool = _snapshots[n]
        if profile == "compact" and PROFILES["compact"]["trim_descriptions"] and n not in ALWAYS_EXPOSED:
            tool = _trimmed(tool)
        tm._tools[n] = tool
    exposed = {t.name for t in tm.list_tools()}
    return {
        "ok": True, "profile": profile, "count": len(exposed),
        "total_available": len(all_names), "removed": removed, "added": added,
        "note": "客户端在下次 tools/list 调用时可见新暴露面（本 SDK 版本不发 list_changed 通知）；切回 full 恢复完整描述",
        "profiles": profiles(),
    }
