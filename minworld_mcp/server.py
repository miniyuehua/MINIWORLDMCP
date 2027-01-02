"""Standard MCP Server exposing MiniWorld automation tools (stdio / Streamable HTTP).

Contract conventions (aligned with production MCP servers):
- structuredContent is the authoritative machine-readable result; text block is a readable summary for large payloads.
- Business rejections (INVALID_PARAMS, NOT_FOUND, CONFIRM_REQUIRED, STALE_REF, EXEC_FAILED...) return isError=False with
  success=false and a structured error{code,message,outcome,retryable}.
- Transport failures (BRIDGE_OFFLINE, TIMEOUT) are reported with clear codes; timeouts carry outcome="unknown" and
  retryable=false so AI never blindly retries non-idempotent mutations. Health tools (mw_ping / mw_native_status) keep
  offline responses as normal results (isError=False) for convenient diagnostics.
"""

import asyncio
import base64
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from . import asset_registry, brief, deep_ops, input_helper, launcher, native_bridge, native_ops, plan_student, plans, quick_ops, route_c_local, route_learner, session_cache, toolsets, ui_fallback, winops
from .config import RUNTIME_DIR, get_config, update_config
from .model_tools import candidate_model_strings

KNOWN_BIZ_CODES = {
    "INVALID_PARAMS", "UNKNOWN_TOOL", "NOT_FOUND", "NOT_SUPPORTED", "CONFIRM_REQUIRED",
    "STALE_REF", "SESSION_UNAVAILABLE", "VALIDATION_FAILED", "TOOL_UNAVAILABLE",
    "REVISION_MISMATCH", "EXEC_FAILED", "COMMAND_EXPIRED",
}

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
RW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
IDEM = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
LUA_EXEC = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

mcp = FastMCP(
    "MiniWorld MCP",
    instructions=(
        "迷你世界 UGC 纯 API 自动化 MCP（UGC3.0，43 个工具，分层暴露：T0 观测 / T1 主链 API / T2 应急 UI / T3 深层原生）。"
        "【证据先行】任何决策（尤其层级升级）前先调 mw_brief 取实际证据快照，禁止凭推测跳层；升级必须逐级 T0→T1→T2→T3 并在 reason 中引用证据。技能配方见 docs/skills/（索引 docs/skills/index.json）。"
        "【工具面】轻任务用 mw_toolset(action=apply, profile=compact) 裁剪暴露省 token（compact/build/debug/full 四档，描述同步压缩），完成后切回 full；mw_toolset 与 mw_brief 任何档位常驻。"
        "【唯一主通道】注入式原生桥 127.0.0.1:7801（mw_bridge.dll v2.7.8），由提权助手常驻自动注入与重注入；"
        "Lua 同步执行唯一入口 mw_lua_exec(confirm=true，支持 session 持久会话)，批量用 mw_native_batch、持久 REPL 用 mw_native_session。"
        "【模型导入】只用 mw_model_import（路线 C 纯 API：.obj/.glb → body.obj+body.png 加密包 → 本地零上传注册 → 真实几何验证挂载，"
        "内容哈希命中自动跳过打包）；移除本地资源用 mw_model_local_remove，查登记表用 mw_asset_registry，恢复模型用 mw_model_recover。"
        "【方块与场景】官方坐标 (x,y,z)，mw_block_place_blocks / mw_block_remove_blocks / mw_block_get；"
        "C++ 批量写块槽 85 走 mw_native_block_write（受 slot_policy 准入护栏保护）；地形+模型+传送一次提交用 mw_scene_commit。"
        "【会话与官方能力】mw_game_launch / mw_local_maps / mw_open_map / mw_game_state / mw_local_maps；"
        "官方编辑器能力统一走 mw_official_tool（7801 直调游戏内 luascript.ugc.mcp.tools.*，无需 7800 HTTP）。"
        "【版本重算】版本更新后先运行 python tools/version_rebase.py，详见 docs/version_rebase_playbook.md。"
    ),
)


# ============================================================================
# 统一响应封装、结构化错误与审计日志
# ============================================================================
def _summarize_for_text(value: Any, max_chars: int, depth: int = 0) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in ("script_text",):
                out[k] = f"<{len(str(v))} chars omitted in text; see script_path or structuredContent>"
            else:
                out[k] = _summarize_for_text(v, max_chars, depth + 1)
        return out
    if isinstance(value, list):
        if len(value) > 6 and depth >= 1:
            return {"_list_count": len(value), "_preview": [_summarize_for_text(x, max_chars, depth + 1) for x in value[:2]]}
        return [_summarize_for_text(x, max_chars, depth + 1) for x in value[:12]]
    if isinstance(value, str) and len(value) > 600 and depth >= 1:
        return value[:600] + f"...(<truncated {len(value)} chars>)"
    return value


def _audit(tool_name: str, ok: bool, is_error: bool, elapsed_ms: float, extra: dict[str, Any] | None = None) -> None:
    try:
        if not get_config().get("audit_log", True):
            return
        p = RUNTIME_DIR / "logs" / "audit.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        # EV-AUDIT-FIX: 审计日志轮转——超过 5MB 滚动为 .1（保留一代），防无界增长。
        try:
            if p.exists() and p.stat().st_size > 5 * 1024 * 1024:
                p.replace(p.with_suffix(".jsonl.1"))
        except Exception:
            pass
        rec = {
            "ts": round(time.time(), 3), "tool": tool_name, "ok": ok, "isError": is_error,
            "elapsed_ms": round(elapsed_ms, 1), "pid": os.getpid(),
        }
        if extra:
            rec["detail"] = extra
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 审计日志失败绝不阻塞业务


_NEXT_HINTS: dict[str, list[str]] = {
    "mw_ping": [
        "建造类任务优先走语义层：mw_brief 快照（含 build_semantics 描述符映射）→ "
        "mw_plan_student(task_type, params) 提案 → mw_plan(execute)；原语手摆仅适用单点修补",
    ],
    "mw_game_state": [
        "建造类任务优先走语义层：mw_brief 快照（含 build_semantics 描述符映射）→ "
        "mw_plan_student(task_type, params) 提案 → mw_plan(execute)",
    ],
    "mw_game_status": [
        "游戏状态确认后，建造类任务走 mw_brief → mw_plan_student 提案 → mw_plan(execute) 语义层",
    ],
    "mw_block_get": [
        "多格批量回读用 mw_plan 的 verify_blocks op（体积感知 sample_rate）或 mw_native_batch；"
        "串行逐格调用在批量任务下放大 RTT 税",
    ],
    "mw_block_place_blocks": [
        "结构化建造（墙/平台/盒/柱阵/清理/塔/阶梯）优先 mw_plan_student 提案：批量合并+回读验证，"
        "自然语言→描述符映射表见 mw_brief.build_semantics",
    ],
    "mw_block_remove_blocks": [
        "区域性清理用 mw_plan_student(task_type='cleanup_region') → mw_plan(execute)；逐格删除仅适用零散单块",
    ],
    "mw_native_batch": [
        "批量回读验证也可走 mw_plan 的 verify_blocks op（体积感知 sample_rate，shaped 语义支持非实心形状）",
    ],
    "mw_native_block_write": [
        "坐标回读验证用 mw_block_get；重复写入复用返回结果中的 obj 地址",
        "多模型+地形一次提交可用 mw_scene_commit",
    ],
    "mw_ui_tree_probe": [
        "确认控件存在后，用 mw_ui_fallback(steps=[...], reason='API 失效原因', confirm=True) 执行应急操作",
    ],
    "mw_ui_fallback": [
        "应急完成后尽快回到纯 API 主链；用 mw_native_status 核对 ui_timeouts 是否增长",
    ],
    "mw_brief": [
        "依据 tiers 升级规则逐级决策；T2/T3 门控工具的 reason 必须引用本快照中的实际字段",
    ],
    "mw_native_callv": [
        "调用完成后用 mw_native_probe(kind=logs) 或 mw_game_state 复核副作用；禁止把 T3 当主链复用",
    ],
    "mw_native_probe": [
        "probe 返回的 module_rva 可喂给离线 tools/vtable_disasm.py 交叉验证后再决定是否 callv",
    ],
    "mw_plan": [
        "先 dry_run 看成本报告（批量合并/后端/RTT 数）再 execute；执行失败重放会从断点续跑",
        "学生网络（蒸馏）产出的 plan 草案必须过 validate+dry_run 再请求确认",
    ],
    "mw_plan_student": [
        "轻量结构化建图任务优先用学生提案（毫秒级、零往返），确认后交 mw_plan(execute) 执行；反馈结果经 mode=feedback 回流",
    ],
    "mw_toolset": [
        "轻任务切 compact 档省 token，完成后切回 full；切换在下次 tools/list 对客户端可见",
    ],
    "mw_model_import": [
        "同一源文件再次导入会自动命中资产登记表并做几何验证挂载",
    ],
    "mw_open_map": [
        "开图后可用 mw_scene_commit 一次提交方块与模型",
    ],
}


def _sanitize_json(obj: Any) -> Any:
    """深度清洗为 JSON 原生类型（EV-BRIEF-HANG 防御）。

    FastMCP 对 structuredContent 走 pydantic 严格序列化：任何非 JSON 原生叶子
    （如裸 type 对象、numpy 标量、Path）会抛 PydanticSerializationError 且异常
    被响应任务吞掉 → 客户端收不到任何响应、无限挂起（审计却 ok=True）。
    此层保证 data 深度可序列化，彻底消除该故障面。"""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, type):
        return obj.__name__
    return str(obj)


def _respond(tool_name: str, data: dict[str, Any], is_error: bool = False, images: list[ImageContent] | None = None,
             started: float | None = None, audit_detail: dict[str, Any] | None = None) -> CallToolResult:
    data = _sanitize_json(data)
    if not is_error and data.get("ok", data.get("success", True)) and "next" not in data:
        hints = _NEXT_HINTS.get(tool_name)
        if hints:
            data = dict(data)
            data["next"] = hints
    elapsed = (time.monotonic() - started) * 1000.0 if started is not None else 0.0
    if audit_detail is None and isinstance(data.get("error"), dict):
        audit_detail = {"error_code": data["error"].get("code")}
    _audit(tool_name, bool(data.get("ok", data.get("success", True))) and not is_error, is_error, elapsed, audit_detail)
    try:  # 学习型路由：执行结果反哺路由决策（失败绝不阻塞业务）
        route_learner.record_call(tool_name, bool(data.get("ok", data.get("success", True))) and not is_error, elapsed, data)
    except Exception:
        pass
    max_chars = int(get_config().get("result_summary_chars", 4000) or 4000)
    full_text = json.dumps(data, ensure_ascii=False, default=str)
    if len(full_text) > max_chars:
        preview = _summarize_for_text(data, max_chars)
        if isinstance(preview, dict):
            preview["_note"] = "结果较大，文本块仅展示摘要/预览；完整结构化数据见 structuredContent"
        text_payload = json.dumps(preview, ensure_ascii=False, default=str)
    else:
        text_payload = full_text
    content: list[Any] = []
    if images:
        content.extend(images)
    content.append(TextContent(type="text", text=text_payload))
    return CallToolResult(content=content, structuredContent=data, isError=is_error)


def _err(code: str, message: str, outcome: str = "failed", retryable: bool = False, upstream: Any = None) -> dict[str, Any]:
    return {"code": code, "message": str(message), "outcome": outcome, "retryable": retryable, "upstream": upstream}


def _normalize_biz_result(res: Any) -> tuple[dict[str, Any], bool]:
    """Convert Lua bridge result into consistent envelope; return (data, is_biz_failure)."""
    if not isinstance(res, dict):
        return {"ok": True, "success": True, "data": res}, False
    failed = res.get("success") is False or res.get("error_code") is not None or ("error" in res and res.get("error") and res.get("success") is not True and "pong" not in res)
    if not failed:
        out = dict(res)
        out.setdefault("ok", True)
        return out, False
    msg = res.get("error") if isinstance(res.get("error"), str) else json.dumps(res.get("error") or "执行失败", ensure_ascii=False)
    raw_code = str(res.get("error_code") or "").upper()
    code = raw_code if raw_code in KNOWN_BIZ_CODES else "EXEC_FAILED"
    mlow = str(msg).lower()
    if code == "EXEC_FAILED":
        if "confirm" in mlow and "required" in mlow:
            code = "CONFIRM_REQUIRED"
        elif "not found" in mlow or "不存在" in str(msg) or "未找到" in str(msg):
            code = "NOT_FOUND"
        elif "invalid" in mlow or "参数" in str(msg):
            code = "INVALID_PARAMS"
    out = {k: v for k, v in res.items() if k != "error"}
    out["ok"] = False
    out["success"] = False
    out["error"] = _err(code, msg, retryable=False)
    return out, True


def _native_op(tool_name: str, action: str, params: dict[str, Any] | None = None, timeout_ms: int = 5000) -> CallToolResult:
    """Run a Lua action on the injected native bridge (no file bridge involved)."""
    started = time.monotonic()
    try:
        res = native_ops.dispatch(action, params or {}, timeout_ms=timeout_ms)
    except native_ops.NativeBridgeUnavailable as e:
        data = {
            "ok": False, "success": False, "offline": True,
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE",
                          f"该操作需要注入式原生桥（127.0.0.1:7801）：{e}；"
                          f"请先以管理员身份运行 {native_bridge.launcher_hint()} 并启动游戏，"
                          "助手在线时会自动注入，也可调用 mw_native_status / mw_native_inject 检查恢复。",
                          retryable=False),
        }
        return _respond(tool_name, data, started=started)
    data, _ = _normalize_biz_result(res)
    data.setdefault("via", "native_bridge")
    return _respond(tool_name, data, started=started)


def _safe_call(tool_name: str, fn, *args, **kwargs) -> CallToolResult:
    started = time.monotonic()
    try:
        res = fn(*args, **kwargs)
        if isinstance(res, dict):
            data = dict(res)
            data.setdefault("ok", True)
            return _respond(tool_name, data, is_error=False, started=started)
        return _respond(tool_name, {"ok": True, "data": res}, is_error=False, started=started)
    except Exception as e:
        # EV-AUDIT-FIX: 此前所有异常统一映射 INVALID_PARAMS——内部错误、桥故障都被标成
        # 参数错误，误导上层 AI 决策。现在：自带 code 的领域异常（PlanError/HelperError）
        # 原样透传；参数类异常 → INVALID_PARAMS；其余 → INTERNAL_ERROR（可重试）。
        code = getattr(e, "code", None)
        if not code:
            code = "INVALID_PARAMS" if isinstance(e, (ValueError, TypeError, KeyError, IndexError)) else "INTERNAL_ERROR"
        data = {"ok": False, "success": False,
                "error": _err(str(code), f"{type(e).__name__}: {e}",
                              retryable=(code == "INTERNAL_ERROR"))}
        return _respond(tool_name, data, is_error=False, started=started)


def _img_content(png_bytes: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(png_bytes).decode("ascii"), mimeType="image/png")


# ============================================================================
# 1. 桥接与生命周期
# ============================================================================
@mcp.tool(annotations=RO)
def mw_ping() -> Any:
    """测试游戏内 Lua 通道连通性：原生桥在线时返回 pong/host_uin（via=native_bridge）；离线时返回 offline=true 与 NATIVE_BRIDGE_UNAVAILABLE 结构化指引。"""
    return _native_op("mw_ping", "ping", {}, timeout_ms=10000)


@mcp.tool(annotations=LUA_EXEC)
def mw_lua_exec(code: str, timeout: float = 15.0, session: str = "", confirm: bool = False, detail: str = "compact") -> Any:
    """【唯一通用 Lua 执行入口】在原生桥（7801）游戏 LuaJIT 状态同步执行 Lua 并返回结构化结果。

    只走 7801 原生桥（同步回读返回值），已移除 7800 提交式回退（旧路径不回读返回值）。
    可选 `session`：在持久命名会话环境执行（变量跨调用保留，不污染 _G）。高权限需 confirm=True。
    高层业务（模型导入、方块、传送等）优先用对应专用工具，它们内部直接调桥不受 confirm 限制。"""
    started = time.monotonic()
    if not confirm:
        return _respond("mw_lua_exec", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_lua_exec 可执行任意 Lua 代码，需 confirm=true", retryable=False),
        }, started=started)
    _native_auto("mw_lua_exec")
    try:
        res = native_bridge.lua(
            code, timeout_ms=max(100, int(float(timeout) * 1000)),
            session=(session or None), detail=("full" if str(detail).lower() == "full" else None),
        )
    except Exception as e:  # noqa: BLE001
        return _respond("mw_lua_exec", {
            "ok": False, "success": False, "via": "native_bridge",
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE", f"原生桥调用失败（不回退 7800）：{e}", retryable=True),
        }, started=started)
    if not res.get("ok") and res.get("stage") in ("transport", "state"):
        return _respond("mw_lua_exec", {
            "ok": False, "success": False, "via": "native_bridge",
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE", "原生桥不可达或 Lua 状态未就绪（已禁用 7800 盲发回退）", retryable=True),
            "native": res,
        }, started=started)
    res["via"] = "native_bridge"
    res["success"] = bool(res.get("ok"))
    return _respond("mw_lua_exec", res, started=started)


@mcp.tool(annotations=RO)
def mw_probe_environment() -> Any:
    """探测游戏 Lua 环境：关键全局绑定类型（io/loadstring/World/Player/Actor/Block 等）与主机 UIN；原生桥在线时走原生通道。"""
    return _native_op("mw_probe_environment", "probe", {}, timeout_ms=15000)


@mcp.tool(annotations=RO)
def mw_probe_lua_import_bindings() -> Any:
    """探测当前客户端 Lua 沙盒是否暴露内部模型导入函数绑定。"""
    return _native_op("mw_probe_lua_import_bindings", "probe_import_bindings", {}, timeout_ms=15000)


# ============================================================================
# 2. 玩家、世界、方块、预制体
# ============================================================================
@mcp.tool(annotations=RO)
def mw_player_get_pos(target: str = "host_player") -> Any:
    """获取玩家/对象世界坐标（world 空间浮点，脚底位置）；原生桥在线时走原生通道（无需 7800）。"""
    return _native_op("mw_player_get_pos", "player_pos", {"target": target})


@mcp.tool(annotations=RW)
def mw_player_teleport(x: float, y: float, z: float, target: str = "host_player") -> Any:
    """传送玩家/对象到指定三维世界坐标 (x, y, z)；原生桥在线时走原生通道。"""
    return _native_op("mw_player_teleport", "teleport", {"x": x, "y": y, "z": z, "target": target})


@mcp.tool(annotations=RW)
def mw_spawn_prefab(
    prefab_id: str | int | None = None, object_type: int | str | None = "Mob",
    x: float = 0, y: float = 0, z: float = 0, num: int = 1,
    asset_id: str | None = None, world_id: int | None = None, trigger: bool = False,
) -> Any:
    """在世界坐标生成预制体/生物对象并返回 objids（非幂等，超时后重试前请先确认是否已生成）。"""
    return _native_op("mw_spawn_prefab", "spawn_prefab", {
        "prefab_id": prefab_id, "object_type": object_type, "x": x, "y": y, "z": z,
        "num": num, "asset_id": asset_id, "world_id": world_id, "trigger": trigger,
    }, timeout_ms=8000)


# EV-EXAM-2 强门控（用户拍板）：批量原语放置/删除必须走语义层。阈值为「零散修补」与
# 「结构化建造」的分界——低于阈值保持原语自由，达到阈值拒绝并返回描述符映射指引。
# 引擎内部批量写走 plans/native_ops 内部 dispatch，不经工具包装层，不受门控影响。
_SEMANTIC_GATE_MIN = 8


def _gate_semantic(tool: str, n: int, kind: str) -> dict[str, Any] | None:
    """批量原语操作的语义层强门控：n>=阈值 → 拒绝并返回描述符映射指引。"""
    if n < _SEMANTIC_GATE_MIN:
        return None
    extra = ("区域性清理请直接用 mw_plan_student(task_type='cleanup_region', params={origin, dx,dy,dz})"
             if kind == "删除" else
             "阶梯/柱阵等形状语义以描述符通道为准（如阶梯=每级渐高实心柱，非对角踏步块）")
    return {
        "ok": False, "success": False,
        "error": _err(
            "SEMANTIC_LAYER_REQUIRED",
            f"批量{kind} {n} 格达到语义层门槛（{_SEMANTIC_GATE_MIN}）：规范化形状语义（阶梯=每级渐高实心柱、"
            "柱阵、空心盒等）只有描述符通道才能保证正确。两条正规路径：①规范形状用 "
            "mw_plan_student(task_type=..., params=...) 提案 → mw_plan(execute, confirm=True)，"
            "task_type 精确取值（封闭词表）=wall/platform/shell_box/pillar_row/cleanup_region/"
            "box_fill/tower/stair_row（自然语言→描述符映射表调 mw_brief 看 build_semantics 节）；"
            "②任意几何用 mw_plan 的 block_fill/"
            "block_write ops（同样享受批量合并+回读验证+幂等重放）。零散单点修补（<" + str(_SEMANTIC_GATE_MIN)
            + " 格）不受此限。" + extra,
            retryable=False),
        "semantic_redirect": {
            "canonical_shapes": "mw_plan_student（8 类封闭词表，语义见 mw_brief.build_semantics）",
            "arbitrary_geometry": "mw_plan(ops=[block_fill/...], mode='execute', confirm=True)",
        },
    }


@mcp.tool(annotations=IDEM)
def mw_block_place_blocks(
    blocks: list[dict[str, Any]] | None = None, box: dict[str, int] | None = None,
    blockid: int | str = 605, color: int | None = None, face: int = 0, batch_per_tick: int = 150,
    mode: str = "place", verify: bool = True,
) -> Any:
    """按官方方块坐标（整数格：x 东+西-，y 上+，z 南+北-）批量放置/替换方块，原生桥在线时直接写入并回读校验。

    blocks: [{x,y,z,blockid?,face?,color?}] 或 box:{x1,x2,y1,y2,z1,z2,blockid?}；
    blockid 例如 1=基岩、605=颜色方块（color 用 0xRRGGBB 整数，默认 -1）；face 朝向 FaceDir：0 西 1 东 2 南 3 北 4 下 5 上；
    mode="place"(默认) 调用官方 Block:PlaceBlock，mode="replace" 调用 Block:ReplaceBlock；
    verify=true（默认）逐格用 Block:GetBlockID 回读比对，返回 verified/mismatch/recolored 计数（闭环校验）。
    注意：带 color 的颜色方块（605）会被引擎量化成预染色方块 id（红→610、黑→602、黄→613…），
    因此带色写入以“该格非空且与放置前不同”判定成功并计入 recolored，实际 id 可用 mw_block_get 读回。
    强门控：批量放置 ≥8 格（EV-EXAM-2 用户拍板）拒绝执行并返回 SEMANTIC_LAYER_REQUIRED——
    规范形状走 mw_plan_student，任意几何走 mw_plan；零散单点修补（<8 格）不受限。"""
    started = time.monotonic()
    try:
        if blocks:
            n = len(blocks)
        elif box:
            n = (abs(box.get("x2", 0) - box.get("x1", 0)) + 1) * \
                (abs(box.get("y2", 0) - box.get("y1", 0)) + 1) * \
                (abs(box.get("z2", 0) - box.get("z1", 0)) + 1)
        else:
            n = 0
        gated = _gate_semantic("mw_block_place_blocks", n, "放置")
        if gated:
            return _respond("mw_block_place_blocks", gated, started=started)
        res = native_ops.place_blocks(blocks=blocks, box=box, blockid=blockid, color=color, face=face,
                                      batch_per_tick=batch_per_tick, mode=mode, verify=verify)
        res.setdefault("via", "native_bridge")
        return _respond("mw_block_place_blocks", res, started=started)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_block_place_blocks", {
            "ok": False, "success": False, "offline": True,
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE", f"方块读写走原生注入桥（官方 UGC Block 服务只在游戏进程内可取）：{e}；"
                          "请先 mw_native_status / mw_native_inject。原生桥在线时会自动重注入。",
                          retryable=False),
        }, started=started)


@mcp.tool(annotations=RO)
def mw_block_get(x: int, y: int, z: int) -> Any:
    """读取指定整数格坐标 (x,y,z) 的方块：返回 blockid（0=空气）与 dir（FaceDir）/data（可选）。"""
    return _safe_call("mw_block_get", native_ops.block_get, x, y, z)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_block_remove_blocks(
    blocks: list[dict[str, Any]] | None = None, box: dict[str, int] | None = None,
    drop: bool = False, verify: bool = True, confirm: bool = False,
) -> Any:
    """删除方块（官方 Block:DestroyBlock）：blocks=[{x,y,z}] 或 box；drop=是否掉落物品；verify=true 回读确认变为空气。破坏性操作，需 confirm=true。
    强门控：批量删除 ≥8 格（EV-EXAM-2 用户拍板）拒绝执行并返回 SEMANTIC_LAYER_REQUIRED——
    区域性清理走 mw_plan_student(task_type='cleanup_region') → mw_plan(execute)；零散修补（<8 格）不受限。"""
    if not confirm:
        return _respond("mw_block_remove_blocks", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_block_remove_blocks 会删除世界上的方块，请传 confirm=true 确认", retryable=False),
        })
    started = time.monotonic()
    try:
        if blocks:
            n = len(blocks)
        elif box:
            n = (abs(box.get("x2", 0) - box.get("x1", 0)) + 1) * \
                (abs(box.get("y2", 0) - box.get("y1", 0)) + 1) * \
                (abs(box.get("z2", 0) - box.get("z1", 0)) + 1)
        else:
            n = 0
        gated = _gate_semantic("mw_block_remove_blocks", n, "删除")
        if gated:
            return _respond("mw_block_remove_blocks", gated, started=started)
        res = native_ops.block_remove(blocks=blocks, box=box, drop=drop, verify=verify)
        res.setdefault("via", "native_bridge")
        return _respond("mw_block_remove_blocks", res, started=started)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_block_remove_blocks", {
            "ok": False, "success": False, "offline": True,
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE", f"原生注入桥不可达：{e}", retryable=False),
        }, started=started)


@mcp.tool(annotations=RO)
def mw_job_status(job_id: str) -> Any:
    """查询本进程原生桥批量方块任务进度（total/done/failed/verified/mismatch/recolored/finished）。"""
    started = time.monotonic()
    js = native_ops.job_status(job_id)
    return _respond("mw_job_status", {**js, "via": "native_bridge"}, started=started)


@mcp.tool(annotations=RW)
def mw_notify(msg: str) -> Any:
    """在游戏内发送系统聊天消息。"""
    return _native_op("mw_notify", "notify", {"msg": msg})


# ============================================================================
# 3. 真实 3D 模型挂载、挂点拼装、动画、道具子部件
# ============================================================================
@mcp.tool(annotations=RW)
def mw_model_set(
    model: str = "", candidates: list[str] | None = None, asset_id: str = "",
    target: str = "host_player", method: str = "auto", enable_custom: bool = True,
) -> Any:
    """给玩家或生物设置三维模型外观，支持候选串用 ChangeCustomModel 布尔结果自动验证。"""
    cand_list = list(candidates or [])
    if model:
        cand_list.append(model)
    if asset_id:
        cand_list.extend(candidate_model_strings(asset_id))
    if not cand_list:
        return _respond("mw_model_set", {"ok": False, "success": False, "error": _err("INVALID_PARAMS", "请提供 model、candidates 或 asset_id 之一")})
    return _native_op("mw_model_set", "set_model", {
        "target": target, "candidates": cand_list, "method": method, "enable_custom": enable_custom,
    }, timeout_ms=45000)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_model_recover(target: str = "host_player", confirm: bool = False) -> Any:
    """恢复角色初始外观模型（会覆盖当前自定义外观，需 confirm=true）。"""
    if not confirm:
        return _respond("mw_model_recover", {"ok": False, "success": False, "error": _err("CONFIRM_REQUIRED", "恢复初始模型会覆盖当前外观，请传 confirm=true 确认")})
    return _native_op("mw_model_recover", "recover_model", {"target": target})


# ============================================================================
# 4. 外部模型资源包制作与全自动导入
# ============================================================================
@mcp.tool(annotations=RW)
def mw_model_import(
    input_path: str = "", model_str: str = "", asset_id: str = "",
    name: str = "", desc: str = "", file_type: int = 0,
    apply: bool = True, target: str = "host_player", restore_after: bool = False,
    texture_path: str = "", expected_submesh: int = 0, verify_timeout: float = 8.0,
    flip_z: bool = False, target_height: float | None = 2.0,
) -> Any:
    """路线 C 纯 API 本地模型导入/挂载（唯一默认模型导入入口，零 UI、零云上传、零审核）。

    支持三种调用：
    - `input_path`（`.obj` / `.glb`）：离线规范化为 `body.obj`+`body.png` → `EncryptFile` 官方 ZipCrypto 打包 →
      `AddNewResource(needUpload=false)` 本地注册 → 挂载 `UGCObj_<logicId>` 并校验真实几何（submesh/matcount/finished，防默认兜底误判）；
      内容哈希命中已验证登记表时跳过打包直接挂载验证。
    - `model_str` 或 `asset_id`（不传 `input_path`）：直接挂载已导入模型并验证几何。
    - `apply=False`：只返回 model_str 不挂载。恢复宿主模型用 `mw_model_recover`。"""
    return _safe_call(
        "mw_model_import", quick_ops.model_quick,
        input_path=input_path, model_str=model_str, asset_id=asset_id,
        target=target, apply=apply, target_height=target_height, flip_z=flip_z,
        name=name, desc=desc, file_type=file_type, texture_path=texture_path,
        restore_after=restore_after, verify_timeout=verify_timeout, expected_submesh=expected_submesh,
    )


@mcp.tool(annotations=DESTRUCTIVE)
def mw_model_local_remove(logic_id: str, confirm: bool = False, delete_file: bool = True) -> Any:
    """删除纯 API 路线 C 注册的本地地图资源（支持传 logicId 或 UGCObj_<id>）。

    安全护栏：仅允许删除 serverId 为空的纯本地资源（云端已上传资源一律拒绝）；
    调用 curMap:RemoveResourceInfo({lid}, false) + curMap:Save() 持久化；
    delete_file=True 时把对应 .uasset 移入 runtime/quarantine/ 隔离而非硬删。需 confirm=True。"""
    return _safe_call("mw_model_local_remove", route_c_local.remove_local_resource,
                      logic_id, confirm=confirm, delete_file=delete_file)


@mcp.tool(annotations=RO)
def mw_asset_registry(input_path: str = "", key: str = "", package_format: str = "auto",
                      target_height: float | None = 2.0, flip_z: bool = False) -> Any:
    """查询内容哈希资产登记表：已导入源文件的 sha256 → model_str / asset_id 映射。

    不传 input_path/key 时返回全部登记条目；传 input_path 时按内容哈希 + 打包变体精确查找。
    由 mw_model_import 在验证几何成功后自动维护。"""
    def _query() -> dict[str, Any]:
        if key or input_path:
            hit = asset_registry.lookup(input_path or None, package_format, target_height, flip_z, key=key or None)
            return {"ok": True, "hit": hit is not None, "entry": hit}
        items = asset_registry.entries()
        return {"ok": True, "count": len(items), "entries": items,
                "next": ["把 entry.model_str 传给 mw_model_import(model_str=...) 可直接挂载"]}
    return _safe_call("mw_asset_registry", _query)


@mcp.tool(annotations=RO)
def mw_official_tool(module: str, tool_name: str = "", args: dict[str, Any] | None = None) -> Any:
    """在游戏引擎主状态通过 7801 原生桥调用官方 Lua 工具模块（luascript.ugc.mcp.tools.*，如 ResourceAssetTools / AssetCreationTools），无需 7800 HTTP 服务。"""
    # EV-AUDIT-FIX: wrapper 实现曾在重构中丢失（函数体只剩 docstring，调用恒返回 None）。
    # dispatch 层 ops.official_tool（native_stdlib.lua）自带 luascript. 白名单 + run/函数双形态调用。
    started = time.monotonic()
    res = native_ops.dispatch("official_tool",
                              {"module": module, "tool_name": tool_name, "args": args or {}},
                              timeout_ms=8000)
    if bool(res.get("success")):
        return _respond("mw_official_tool",
                        {"ok": True, "module": res.get("module"), "tool_name": res.get("tool_name"),
                         "result": res.get("result")}, started=started)
    return _respond("mw_official_tool",
                    {"ok": False,
                     "error": _err(str(res.get("error_code") or "EXEC_FAILED"), str(res.get("error")), retryable=False)},
                    started=started, is_error=True)

# ============================================================================
# 6. 视觉截图（含 Set-of-Mark 编号标注）与 Win32 精确像素操作
# ============================================================================
@mcp.tool(annotations=RO)
def mw_ui_screenshot(hwnd: int = 0, scope: str = "client") -> Any:
    """截取游戏客户区（默认，物理像素 client_px，与 mw_ui_click 默认坐标 1:1 对应）或窗口外框。返回 PNG Image 与几何元数据。"""
    started = time.monotonic()
    try:
        png_bytes, path, meta = winops.screenshot_game(hwnd=hwnd or None, scope=scope)
    except Exception as e:
        return _respond("mw_ui_screenshot", {"ok": False, "success": False, "error": _err("EXEC_FAILED", str(e))}, started=started)
    out = {"ok": True, "screenshot_path": str(path) if path else None, "window_rect": meta, "coord_space": meta["coord_space"]}
    return _respond("mw_ui_screenshot", out, images=[_img_content(png_bytes)], started=started)


# ============================================================================
# 6.5 应急 UI 备选通道（FGUI 语义优先；仅在纯 API 失效/超时后使用，强制门控）
# ============================================================================
@mcp.tool(annotations=RO)
def mw_ui_tree_probe(name: str = "", text: str = "", cls: str = "", path: str = "",
                     root: str = "", limit: int = 20, mark: bool = False) -> Any:
    """【应急 UI 备选·只读诊断】在 FGUI 界面树中按 text/name/cls/path 语义查找控件（不点击、不写入）。

    用途：纯 API 失效或等待超时前，先探测 UI 备选通道是否可行（桥是否存活、目标控件是否在树上）。
    mark=True 时附带 Set-of-Mark 编号标注截图（client_px 像素空间）。真正执行点击/输入用 mw_ui_fallback（需 confirm+reason）。"""
    started = time.monotonic()
    sel = {k: v for k, v in {"name": name, "text": text, "cls": cls, "path": path, "root": root}.items() if v}
    bridge = native_ops.NativeBridgeAdapter()
    matches = ui_fallback.find_nodes(bridge, sel, limit=max(1, int(limit)))
    out: dict[str, Any] = {
        "ok": True, "via": "ui_tree_probe", "selector": sel,
        "matched_count": len(matches), "matches": matches[: max(1, int(limit))],
        "bridge_health": ui_fallback.bridge_health(),
    }
    if mark and matches:
        try:
            png, meta = ui_fallback.capture_game_screenshot(bridge, mark_targets=matches)
            out["screenshot_meta"] = {k: meta.get(k) for k in ("source", "image_size", "pixel_space")}
            out["marks"] = meta.get("marks", [])
        except Exception as e:
            out["mark_error"] = str(e)
            return _respond("mw_ui_tree_probe", out, started=started)
        return _respond("mw_ui_tree_probe", out, images=[_img_content(png)], started=started)
    return _respond("mw_ui_tree_probe", out, started=started)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_ui_fallback(steps: list[dict[str, Any]] | None = None, reason: str = "",
                   confirm: bool = False, hwnd: int = 0) -> Any:
    """【应急 UI 备选·写操作】仅在纯 API 完全失效或等待超时后使用：执行标定 FGUI 语义步骤。

    步骤 action：fgui_click / fgui_wait / fgui_set / fill_file_dialog / click|key|hotkey（Win32 显式兜底）。
    强制门控：必须 confirm=True 且给非空 reason（写入返回与审计）；环境变量 MW_UI_FALLBACK=0 可整体停用。
    升级原则：语义选择器（按钮文字/名称/类名/路径）优先，盲坐标仅作步骤内显式 fallback，绝不静默盲点。"""
    started = time.monotonic()
    res = ui_fallback.execute_fallback_steps(
        native_ops.NativeBridgeAdapter(), list(steps or []), reason=reason,
        confirm=confirm, hwnd=hwnd or None,
    )
    if not res.get("ok") and res.get("error_code") in ui_fallback.GATE_ERROR_CODES:
        return _respond("mw_ui_fallback", res, is_error=True, started=started)
    return _respond("mw_ui_fallback", res, started=started)


# ============================================================================
# 6.8 T0 决策证据包 + T3 深层原生逃生舱（强制门控；让 AI 知道但不轻易使用）
# ============================================================================
@mcp.tool(annotations=RO)
def mw_brief() -> Any:
    """【T0 决策前必读】一次调用返回全部只读态势证据：桥健康、游戏状态、路线C台账（current_focus/未决义务/证据计数）、资产登记、最近失败审计、可用技能索引与分层升级规则。

    纪律：任何层级升级或方案选择前必须先取本证据；升级 reason 必须引用本快照字段，禁止凭推测跳层。"""
    started = time.monotonic()
    data = brief.build_brief()
    return _respond("mw_brief", data, started=started)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_native_callv(obj: str, name: str = "", func: str = "", slot: int | None = None,
                    arg1: int = 0, arg2: int = 0, arg3: int = 0, arg4: int = 0, arg5: int = 0,
                    coord: str = "", timeout: float = 10.0, reason: str = "",
                    confirm: bool = False) -> Any:
    """【T3 深层原生·终极逃生舱】直调虚表槽或原生函数。slot 形式优先（活虚表+RTTI 校验解析地址，不手搓地址）；func 形式必须落在游戏模块镜像内。

    强制门控：confirm=True + 非空 reason（必须引用 mw_brief/状态工具的实际证据，说明 T1 API 与 T2 UI 备选为何无法达成）。
    未经 tools/vtable_disasm.py 离线审定语义的槽位严禁盲调（历史崩溃教训）。MW_DEEP_NATIVE=0 可整体停用本层。
    日常业务严禁使用本工具——它是排错/逆向验证的最后一层，不是 T1 的替代品。"""
    started = time.monotonic()
    gate = deep_ops.check_deep_gate(confirm, reason)
    if gate:
        return _respond("mw_native_callv", gate, is_error=True, started=started)
    res = deep_ops.deep_callv(obj, name=name, func=func, slot=slot, arg1=arg1, arg2=arg2,
                              arg3=arg3, arg4=arg4, arg5=arg5, coord=coord or "", timeout=timeout)
    res.update({"via": "deep_native", "reason": reason})
    return _respond("mw_native_callv", res, started=started)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_native_probe(kind: str = "probe", addr: str = "", read: int = 64, rtti_name: str = "",
                    read_bytes: int = 64, max_results: int = 20, since: int = 0, limit: int = 100,
                    level: str = "", event: str = "", reason: str = "",
                    confirm: bool = False) -> Any:
    """【T3 深层原生·强制门控】只读深层诊断：kind=probe 任意内存读取（返回 hex/qwords/module_rva）；kind=objects 按 RTTI 类名堆扫存活实例；kind=logs 查询桥内操作日志环。

    强制门控：confirm=True + 非空 reason（引用实际证据）。probe 返回的 module_rva 可喂给离线 vtable_disasm 交叉验证。
    优先级提醒：T0 的 mw_native_status / mw_game_state / mw_mcp_audit_log 已覆盖大部分诊断，先用它们。"""
    started = time.monotonic()
    gate = deep_ops.check_deep_gate(confirm, reason)
    if gate:
        return _respond("mw_native_probe", gate, is_error=True, started=started)
    res = deep_ops.deep_probe(kind, addr=addr, read=read, rtti_name=rtti_name,
                              read_bytes=read_bytes, max_results=max_results,
                              since=since, limit=limit, level=level, event=event)
    res.update({"via": "deep_native", "reason": reason})
    return _respond("mw_native_probe", res, started=started)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_plan(ops: list[dict[str, Any]] | None = None, mode: str = "dry_run", confirm: bool = False) -> Any:
    """【Plan IR 执行引擎】声明式操作计划：mode=validate（封闭词表+参数校验）/ dry_run（默认：批量合并+后端调度+成本估算报告）/ execute（后端分发执行，幂等可重放，写操作需 confirm=True）。

    ops 为声明式 op 列表（封闭词表：block_fill/block_write/verify_blocks/model_import/lua/scene_commit，
    封闭词表由注册表强制，未知 op loudly 拒绝）。引擎自动合并相邻写块（吃掉 334× 往返税）、
    按 route_learner 经验选后端、干跑返回 RTT 数/预计耗时/门控需求；执行失败即停，重放从断点续跑。
    execute 成功且 plan_id 命中学生提案/教师修订时，服务端自动捕获反馈（accepted/verified 从
    verify_blocks 回读推导，响应附 auto_feedback 字段）——agent 无需再手动两阶段反馈，
    手动补充仍兼容（幂等去重）。API 事实在注册表（version_rebase 跟随更新），神经网络学生只学组合——设计铁律见 plans.py docstring。"""
    started = time.monotonic()
    try:
        if mode == "validate":
            out = {"ok": True, "validated_ops": len(plans.validate_ops(ops or [])),
                   "vocab": plans.VOCAB}
        elif mode == "dry_run":
            out = plans.dry_run(plans.validate_ops(ops or []))
        elif mode == "execute":
            out = plans.execute(ops or [], confirm=confirm)
            # EV-FBAUTO-1 反馈自动化：execute 命中学生提案/教师修订 → 服务端自动
            # 完成 accepted/verified 反馈捕获（verified 从 verify_blocks 回读推导），
            # agent 无需手动两阶段反馈；幂等去重，绝不阻塞执行主链。
            if isinstance(out.get("plan_id"), str) and out.get("plan_id"):
                try:
                    fb = plan_student.auto_capture(out["plan_id"],
                                                   out.get("results") or [])
                    if fb.get("captured") or fb.get("dedup"):
                        out["auto_feedback"] = fb
                except Exception as e:  # noqa: BLE001
                    out["auto_feedback"] = {"captured": False, "error": str(e)}
        else:
            out = {"ok": False, "error": {"code": "MODE_UNKNOWN",
                                          "message": f"mode='{mode}' 不支持，可选 validate/dry_run/execute"}}
    except plans.PlanError as e:
        out = {"ok": False, "error": {"code": e.code, "message": e.message}}
    return _respond("mw_plan", out, is_error=not out.get("ok", False), started=started)


@mcp.tool(annotations=RO)
def mw_plan_student(task_type: str = "", params: dict[str, Any] | None = None,
                    mode: str = "propose", accepted: bool | None = None,
                    teacher_plan: list[dict[str, Any]] | None = None,
                    verified: bool | None = None,
                    proposal_id: str = "", note: str = "",
                    text: str = "") -> Any:
    """【D1 蒸馏学生·plan 提案者 + D2 级联路由】纯 numpy 小网络（约 34 万参数，微秒级前向）：结构化任务描述符 → op 骨架 → 确定性组合引擎填数值槽 → validate+dry_run。训练侧 torch/CUDA（tools/train_plan_proposer.py），服务侧不 import torch。

    mode=propose（默认）：task_type∈{wall,platform,shell_box,pillar_row,cleanup_region,box_fill,tower,stair_row}（封闭词表 8 类，训练分布外 loudly 拒绝）+ params（结构化数值槽，零自然语言）→ 返回完整 Plan IR 草案 + 成本估算 + router 建议（LinUCB 级联：student_first=信任草案直接走 mw_plan(execute)；teacher_direct=先让云端修订再执行，奖励语义见反馈；建议调教师时附 teacher_exemplars 最相似已验证对供标注一致性）。**提案绝不执行**。
    mode=parse：中文意图正规化基线（规则式确定性，零模型）：text=自然语言表述（如「在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410」）→ 返回封闭词表任务描述符 {task, params}（_validate_task 严格校验；steps/step_gap 等别名自动归一）；缺参/不识别 loudly 报错。mode=ask：parse 后直接 propose（一步拿 task + 完整 Plan IR 草案）。
    mode=feedback：云端确认结果回流（schema v2，两阶段）。**通常无需手动调用**：mw_plan(execute)
    命中学生提案/教师修订时服务端已自动捕获（auto_feedback 字段，幂等去重）。手动补充仅用于：
    ①执行前的事前修订登记（accepted=False + teacher_plan，agr 精确比对：哈希相等=多余调用 reward-1，
    不同=有用调用 reward+(1-τ)/τ）②verify 语义外的真值补充（verified=True/False，student_first
    verified=True→+1/False→-1，真值来自 verify_blocks 回读）。奖励实时喂 cascade LinUCB
    （探索红利仅 teacher_direct，arXiv:2612.45373 消融）。
    mode=exemplars：教师 few-shot 范例查询——replay 真值对（信任加权）+ plan_cache 缓存骨架按结构相似度合并排序（零 embedding）。
    mode=stats：接受率+奖励+分臂统计。mode=info：权重元信息。三铁律见 plan_student.py docstring。"""
    started = time.monotonic()
    act = (mode or "propose").strip().lower()
    try:
        if act == "parse":
            from minworld_mcp import nl_parse
            out = {"ok": True, "task": nl_parse.parse_request(text, params, task_type)}
        elif act == "ask":
            from minworld_mcp import nl_parse
            _task = nl_parse.parse_request(text, params, task_type)
            out = {"ok": True, "task": _task, **plan_student.propose(_task)}
        elif act == "propose":
            task = {"task": (task_type or "").strip(),
                    "params": dict(params or {})}
            # ok=True 显式带上：propose 返回体无 ok 键，曾致成功提案被 is_error 逻辑
            # 误标为失败（审计/经验账本/客户端 isError 三处污染，EV-EXAM-3 发现）。
            out = {"ok": True, **plan_student.propose(task)}
        elif act == "feedback":
            if not proposal_id:
                out = {"ok": False, "error": {"code": "PROPOSAL_ID_REQUIRED",
                                              "message": "feedback 需要提供 propose 返回的 proposal_id"}}
            elif accepted is None and verified is None:
                out = {"ok": False, "error": {"code": "FEEDBACK_REQUIRED",
                                              "message": "feedback 需要显式 accepted=True/False（决策阶段）或 verified=True/False（验证阶段）"}}
            else:
                out = {"ok": True, **plan_student.record_feedback(
                    proposal_id, accepted=accepted, teacher_plan=teacher_plan,
                    verified=verified, note=note)}
        elif act == "stats":
            out = {"ok": True, **plan_student.stats()}
        elif act == "info":
            out = {"ok": True, **plan_student.info()}
        elif act == "exemplars":
            from minworld_mcp import exemplars as _ex
            out = _ex.for_task({"task": (task_type or "").strip(),
                                "params": dict(params or {})}, k=3)
        else:
            out = {"ok": False, "error": {"code": "MODE_UNKNOWN",
                                          "message": f"mode='{act}' 不支持，可选 propose/parse/ask/feedback/exemplars/stats/info"}}
    except FileNotFoundError as e:
        out = {"ok": False, "error": {"code": "STUDENT_NOT_TRAINED", "message": str(e)}}
    except ValueError as e:
        if act in ("parse", "ask"):
            out = {"ok": False, "error": {"code": "PARSE_FAILED", "message": str(e)},
                   "hint": "中文意图解析失败：补齐缺失参数或改传结构化 params（键名见 mw_brief.build_semantics）；mode=propose 可跳过解析"}
        else:
            out = {"ok": False, "error": {"code": "STUDENT_COMPOSE_ERROR", "message": str(e)},
                   "hint": "任务描述符可能超出训练分布（封闭词表强制）；扩数据集后重跑 tools/train_plan_proposer.py"}
    except plans.PlanError as e:
        out = {"ok": False, "error": {"code": e.code, "message": e.message}}
    return _respond("mw_plan_student", out, is_error=not out.get("ok", False), started=started)


@mcp.tool(annotations=IDEM)
def mw_toolset(action: str = "current", profile: str = "") -> Any:
    """【b 路线·运行时工具面管理】按任务强度动态增删暴露的 MCP 工具。action=current 查看当前档位；action=profiles 列出全部档位；action=apply + profile=full/compact/build/debug 切换档位。

    compact=轻任务最小面（描述压缩省 token）；build=建图全集；debug=排错全集（含 T2/T3）；full=全部恢复完整描述。
    mw_toolset 与 mw_brief 在任何档位都保留。注意：客户端在下次 tools/list 才看到新暴露面。"""
    started = time.monotonic()
    act = (action or "current").strip().lower()
    if act == "current":
        data = toolsets.current(mcp)
    elif act == "profiles":
        data = {"ok": True, "profiles": toolsets.profiles(), "current": toolsets.current(mcp)["profile"]}
    elif act == "apply":
        data = toolsets.apply(mcp, profile.strip() or "compact")
        if not data.get("ok"):
            return _respond("mw_toolset", data, is_error=True, started=started)
    else:
        data = {"ok": False, "error_code": "ACTION_UNSUPPORTED",
                "error": "action 仅支持 current / profiles / apply"}
        return _respond("mw_toolset", data, is_error=True, started=started)
    return _respond("mw_toolset", data, started=started)


# ============================================================================
# 7. 三维世界坐标、相机投影与轴向标定
# ============================================================================
# ============================================================================
# 7.5 游戏自动拉起与屏幕坐标 Lua 桥自动注入
# ============================================================================
@mcp.tool(annotations=RO)
def mw_game_status() -> Any:
    """检查迷你世界进程、进程权限级别（IL）、窗口几何、UAC 弹窗、输入小助手与 Lua 桥在线状态（只读）。"""
    def _run():
        st = launcher.game_status()
        st["input_helper"] = input_helper.helper_status()
        return st
    return _safe_call("mw_game_status", _run)


@mcp.tool(annotations=IDEM)
def mw_game_launch(launch_if_missing: bool = True, restore_window: bool = True, allow_uac: bool = False,
                   timeout: float = 120.0) -> Any:
    """自动拉起迷你世界微端启动器（自动携带登录参数）并等待游戏窗口，支持 Alt+Tab 系统级恢复窗口到前台。"""
    def _run():
        hwnd, meta = launcher.ensure_game_window(launch_if_missing=launch_if_missing, timeout=timeout)
        out: dict[str, Any] = {"ok": hwnd is not None, "hwnd": hwnd, "launch": meta}
        if hwnd and restore_window:
            out["restore"] = launcher.restore_game_window(hwnd, allow_uac=allow_uac)
        st = launcher.game_status()
        st.pop("lua_bridge", None)
        out["game_status"] = st
        if not hwnd:
            out["error"] = _err("GAME_WINDOW_NOT_FOUND", "游戏窗口未在超时内出现；若有 UAC 或登录弹窗请先确认。", retryable=True)
        return out
    return _safe_call("mw_game_launch", _run)


# ============================================================================
# 7.6 7800 高层 IO 编排（纯 JSON、无截屏、无 OCR）
# ============================================================================
# ============================================================================
# 7.7 原生桥（提权注入 mw_bridge.dll，127.0.0.1 结构化端口，Lua 完整读回）
#     主 IO 通道：日志查询 / API 反射 / 会话 / 批处理 / 高频动作，尽量不依赖 7800。
# ============================================================================
def _native_auto(reason: str = "mcp_tool") -> None:
    """Best-effort: make sure the native bridge is reachable before an execution tool runs.

    Auto-injects when the elevated helper is alive (throttled inside native_bridge.auto_inject),
    so callers never need to invoke mw_native_inject manually. Never raises.
    """
    try:
        if not native_bridge.health(timeout=0.8).get("reachable"):
            native_bridge.auto_inject(reason=reason)
    except Exception:  # noqa: BLE001
        pass


@mcp.tool(annotations=RO)
def mw_native_status() -> Any:
    """查询原生桥状态：提权注入助手是否在线、mw_bridge.dll 的 127.0.0.1 端口是否可达、
    游戏 Lua 状态（lua_State*）是否已捕获、桥进程 PID 与端口号，以及桥能力摘要（version/features/limits）、
    自动注入状态（auto：是否启用、最近一次尝试原因/结果、注入次数）。
    注入是自动的：助手在线时，MCP 后台监视器与各工具会在桥离线时自动注入并等待就绪，无需手动调用 mw_native_inject。
    原生桥就绪后 mw_lua_exec / mw_native_session / mw_native_batch 会直接同步返回结构化结果。"""
    return _safe_call("mw_native_status", native_bridge.status)


@mcp.tool(annotations=RW)
def mw_native_inject(pid: int | None = None) -> Any:
    """强制注入随包 mw_bridge.dll 并等待 7801 端口与 Lua 状态就绪（通常自动注入即可，无需手调）。
    Lua 状态由桥自身 IAT hooks 在游戏每帧执行 Lua 时捕获，已移除 7800 触发兜底。"""
    return _safe_call("mw_native_inject", native_bridge.ensure_injected, pid=pid)


@mcp.tool(annotations=RO)
def mw_native_rtti(name: str = "", module: str = "") -> Any:
    """查询引擎模块的 RTTI 类索引（原生桥 v2.5+，L1 逆向地基）。

    name 不传：返回引擎模块摘要（类总数 / vtable 总数 / 模块路径 / 构建耗时）。
    name="ScriptBridge"：返回该类的 vtable RVA 列表与函数槽数。定位算法与游戏版本无关
    （vtable[-1]->COL->TypeDescriptor 运行时反查），旧版 V 类前缀（如 VScriptBridge）自动剥离匹配；
    返回结构跨版本稳定，可用于确认桥接类（ScriptBridge/CallLuaFunctionCommand 等）是否结构未变。
    只读磁盘分析（memory-mapped），不触碰游戏内存。"""
    return _safe_call("mw_native_rtti", native_bridge.rtti, name, module)


@mcp.tool(annotations=RO)
def mw_native_slot_policy() -> Any:
    """槽语义知识库 + 启动体检（原生桥 v2.7.6+）：核对 resources/slot_semantics.json 与在线桥准入白名单、
    黑名单 RVA 及 World 主虚表槽数；发现版本漂移/未验证槽开启时返回自愈命令，不盲目直调。"""
    try:
        def _with_cache() -> dict[str, Any]:
            res = dict(session_cache.policy_check())
            res["session_cache"] = session_cache.status()
            return res
        return _safe_call("mw_native_slot_policy", _with_cache)
    except Exception as e:
        return _respond("mw_native_slot_policy", {"ok": False, "success": False, "error": str(e)})


@mcp.tool(annotations=DESTRUCTIVE)
def mw_native_block_write(obj: str, items: list[Any], name: str = "World", slot: int = 85,
                          src: int = 3, confirm: bool = False) -> Any:
    """C++ 批量原生写块（原生桥 v2.7.5+，单次 HTTP 往返循环调用纯引擎虚表槽）。

    在桥线程内按 World 槽 85 原语逐格写入，不经 Lua VM / OnCreate 回调链，
    避免每格一次 HTTP/JSON 往返（实测单格 ~50us，万格级建图的性能质变点）。
    items: [{x,y,z,blockid,state}] 或紧凑数组 [x,y,z,blockid,state]；
    obj 由 mw_native_objects(name="World") 得到的主虚表实例；slot 必须先经
    slot_semantics 白名单验证。写操作不可逆，需 confirm=true。"""
    if not confirm:
        return _respond("mw_native_block_write", {"ok": False, "success": False,
                                                  "error": _err("CONFIRM_REQUIRED", "批量原生写块需 confirm=true")})
    return _safe_call("mw_native_block_write", native_bridge.block_write,
                      obj, name, slot, items, src)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_scene_commit(
    blocks: list[Any] | None = None, box: dict[str, int] | None = None,
    blockid: int | str = 605, models: list[dict[str, Any]] | None = None,
    teleport: dict[str, Any] | None = None, obj: str = "", name: str = "World",
    slot: int = 85, src: int = 3, confirm: bool = False,
) -> Any:
    """声明式一次提交场景：批量原生写块 + 模型挂载（走内容哈希快路径）+ 可选玩家传送。

    obj 留空时自动使用会话级缓存的 World 实例句柄（游戏重启自动失效，UUID 漂移时自动重扫一次），
    避免每次建图重复 4GB 堆扫。blocks 为 [{x,y,z,blockid,state}] / [x,y,z,blockid,state]，
    box 为 {x0,x1,y0,y1,z0,z1,blockid?,state?}；models 为 [{input_path|model_str|asset_id,target?}]。
    写操作不可逆，需 confirm=true；单次写块上限 20000，超出自动分片。"""
    return _safe_call("mw_scene_commit", quick_ops.scene_commit,
                      blocks, box, blockid, models, teleport, obj, name, slot, src, confirm)


@mcp.tool(annotations=RW)
def mw_native_config(action: str = "get", features: dict[str, bool] | None = None, persist: bool = True) -> Any:
    """【原生桥功能开关 · 端口功能自由控制】查看或动态启停 7801 原生桥的端点功能组，运行时即时生效。

    action="get"：返回当前功能开关表 {lua,batch,wait,watch,stream,logs,api,modules,session,config}、
    持久化文件路径与常开诊断端点清单（/health /state /capabilities 永远可用）。
    action="set"：features 传 {"lua":false} 等布尔映射（可用名同上），立即生效；persist=true（默认）写入
    桥配置目录的 native_bridge_features.json 侧车文件，游戏/桥重启后仍保持。
    被禁用的端点返回 HTTP 403 {"error":"feature_disabled","feature":"..."}，并附重新启用提示；
    典型用途：只读巡检时关闭 lua/batch 执行面（最小攻击面），或临时停用 watch/stream 释放 UI 线程。
    未知功能名会被拒绝；旧版 DLL（无 /config）返回明确错误。"""
    started = time.monotonic()
    try:
        if str(action).lower() == "set":
            res = native_bridge.bridge_config_set(features or {}, persist=persist)
        else:
            res = native_bridge.bridge_config()
        res["success"] = bool(res.get("ok"))
        return _respond("mw_native_config", res, started=started)
    except native_bridge.NativeBridgeError as e:
        offline = str(e.code) in ("NO_BRIDGE_CONFIG", "BRIDGE_UNREACHABLE")
        msg = str(e) if not offline else (
            f"该操作需要注入式原生桥（127.0.0.1:7801）：{e}；"
            f"请先以管理员身份运行 {native_bridge.launcher_hint()} 并启动游戏，助手在线时会自动注入。")
        data = {"ok": False, "success": False,
                "error": _err(e.code, msg, retryable=offline or str(e.code) == "BAD_REQUEST")}
        if offline:
            data["offline"] = True
        return _respond("mw_native_config", data, started=started)


@mcp.tool(annotations=LUA_EXEC)
def mw_native_session(code: str, session: str = "repl", reset: bool = False, timeout_ms: int = 5000,
                      confirm: bool = False) -> Any:
    """【原生桥交互会话 · REPL】在命名会话环境里执行 Lua，变量在多次调用间持久（`x = 1` 后再 `return x` 得 1）。
    环境表存于 Lua registry（__index=_G），不污染 _G/地图存档；reset=true 先清空该会话再执行（code 可留空）。
    适合智能体分步探索：定义局部工具函数、缓存对象 id、逐次查询状态，减少重复代码与 7800 往返。需 confirm=true。"""
    if not confirm:
        return _respond("mw_native_session", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_native_session 可在游戏进程内执行任意 Lua 代码，请确认代码安全后传 confirm=true 调用", retryable=False),
        })
    started = time.monotonic()
    out: dict[str, Any]
    try:
        _native_auto("mw_native_session")
        if reset:
            r = native_bridge.reset_session(session=session)
            if not r.get("ok"):
                return _respond("mw_native_session", {"ok": False, "success": False, "reset": r,
                                                      "error": _err("EXEC_FAILED", f"会话重置失败: {r.get('error')}")}, started=started)
        if not code.strip():
            return _respond("mw_native_session", {"ok": True, "session": session, "reset": bool(reset)}, started=started)
        res = native_bridge.lua(code, timeout_ms=timeout_ms, session=session)
        res["session"] = session
        res["success"] = bool(res.get("ok"))
        if reset:
            res["reset"] = True
        return _respond("mw_native_session", res, started=started)
    except Exception as e:  # noqa: BLE001
        return _respond("mw_native_session", {"ok": False, "success": False,
                                              "error": _err("INTERNAL_ERROR", f"{type(e).__name__}: {e}")}, started=started)


@mcp.tool(annotations=LUA_EXEC)
def mw_native_batch(codes: list[str] | None = None, session: str = "", timeout_ms: int = 5000,
                    confirm: bool = False) -> Any:
    """【原生桥批处理】一次往返连续执行多段 Lua（最多 32 段），逐条返回 {ok,count,results,elapsed_ms}。
    同一 UI 线程调度内顺序执行，省去多次 HTTP/消息往返；任一段失败不影响后续段（顶层 ok=是否全部成功）。
    session 可选（同会话共享持久环境）。高权限能力，需 confirm=true。"""
    if not confirm:
        return _respond("mw_native_batch", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_native_batch 可在游戏进程内执行任意 Lua 代码，请确认代码安全后传 confirm=true 调用", retryable=False),
        })
    items = [c for c in (codes or []) if isinstance(c, str) and c.strip()]
    if not items:
        return _respond("mw_native_batch", {"ok": False, "success": False,
                                            "error": _err("INVALID_PARAMS", "codes 不能为空（最多 32 段 Lua 代码）")})
    if len(items) > 32:
        return _respond("mw_native_batch", {"ok": False, "success": False,
                                            "error": _err("INVALID_PARAMS", f"一次最多 32 段，收到 {len(items)} 段")})
    _native_auto("mw_native_batch")
    return _safe_call("mw_native_batch", native_bridge.batch, items, session=session, timeout_ms=timeout_ms)


# ============================================================================
# 7.7b 原生桥状态流（探针 / 长轮询事件流 / 条件等待）与无 UI 打开本地地图
# ============================================================================
@mcp.tool(annotations=LUA_EXEC)
def mw_native_wait(code: str, timeout_ms: int = 8000, interval_ms: int = 150, session: str = "",
                   confirm: bool = False) -> Any:
    """【条件等待 · 阻塞直到 Lua 条件成立】在游戏 UI 线程按 interval_ms 轮询执行 code，首个返回值 truthy 立即返回；
    比“sleep 后再查”更准确，适合等待地图加载完成（return IsUGCEditMode() == true）、等待世界/角色就绪、
    等待某变量/背包/方块状态满足条件等。返回值：满足时 {ok:true, satisfied:true, waited_ms, attempts, results:[...]}；
    超时 {ok:true, satisfied:false, timeout:true, waited_ms, attempts, last}；条件代码自身报错会立即返回错误结果。
    timeout_ms 100..60000，interval_ms 20..5000；session 可选（在命名会话环境里求值，变量持久）。高权限能力，需 confirm=true。"""
    if not confirm:
        return _respond("mw_native_wait", {"ok": False, "success": False,
                                           "error": _err("CONFIRM_REQUIRED", "mw_native_wait 会在游戏内执行任意 Lua 代码，请确认代码安全后传 confirm=true", retryable=False)})
    _native_auto("mw_native_wait")
    return _safe_call("mw_native_wait", native_bridge.wait, code, timeout_ms=timeout_ms, interval_ms=interval_ms,
                      session=(session or None))


@mcp.tool(annotations=RO)
def mw_local_maps(name_contains: str = "") -> Any:
    """【本地地图列表】通过原生桥 Lua 枚举本机地图存档（WorldArchiveMgr:getMyWorldList）：
    每项含 index / worldid / name / worldtype / gameLabel / owneruin 等，并返回当前世界 cur_world（大厅为 0）。
    name_contains 可按名称或 worldid 子串过滤。全程在游戏进程内查询，不点击任何 UI；
    拿到的 worldid 可直接交给 mw_open_map 无 UI 进入地图。"""
    _native_auto("mw_local_maps")
    try:
        res = native_ops.dispatch("list_maps", {"filter": name_contains or ""}, timeout_ms=6000)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_local_maps", {"ok": False, "success": False,
                                          "error": _err("NATIVE_BRIDGE_UNAVAILABLE", str(e), retryable=True)})
    res.setdefault("ok", bool(res.get("success", True)))
    return _respond("mw_local_maps", res)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_open_map(worldid: int | None = None, index: int | None = None, name_contains: str = "",
                confirm: bool = False, wait_enter: bool = True, timeout_ms: int = 10000) -> Any:
    """【无需点 UI · 直接打开本地地图】在游戏进程内调用 WorldArchiveMgr:requestEnterWorld(worldid) 进入地图
    （不经过大厅菜单、不移动/点击鼠标；从大厅或其它地图直接切到目标地图的编辑态）。
    目标地图三选一：worldid（mw_local_maps 返回的 id）、index（列表下标，0 起）、name_contains（名称子串，需唯一匹配）。
    wait_enter=true 时随后用条件等待确认进入完成（当前世界 id 变为目标 或 IsUGCEditMode()==true），返回
    {ok, worldid, name, accepted, entered, waited_ms, attempts, cur_world_before, method}；
    若受理但超时未确认：ok=true 且 entered=false, timeout=true（可继续用 mw_native_wait / mw_game_state 观察）。
    会离开当前地图，需 confirm=true。"""
    started = time.monotonic()
    if not confirm:
        return _respond("mw_open_map", {"ok": False, "success": False,
                                        "error": _err("CONFIRM_REQUIRED", "打开地图会离开当前世界，请确认后传 confirm=true", retryable=False)}, started=started)
    _native_auto("mw_open_map")
    try:
        listing = native_ops.dispatch("list_maps", {"filter": "" if worldid is not None else (name_contains or "")}, timeout_ms=6000)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_open_map", {"ok": False, "success": False,
                                        "error": _err("NATIVE_BRIDGE_UNAVAILABLE", str(e), retryable=True)}, started=started)
    maps = listing.get("maps") or []
    target: dict[str, Any] | None = None
    if worldid is not None:
        for m in maps:
            if str(m.get("worldid")) == str(worldid):
                target = m
                break
    elif index is not None:
        if 0 <= int(index) < len(maps):
            target = maps[int(index)]
    else:
        needle = str(name_contains or "").lower()
        hits = [m for m in maps if needle and needle in str(m.get("name") or "").lower()] if needle else []
        if len(hits) == 1:
            target = hits[0]
        elif len(hits) > 1:
            return _respond("mw_open_map", {"ok": False, "success": False,
                                            "error": _err("INVALID_PARAMS", f"name_contains 匹配到 {len(hits)} 张地图，请改用 worldid"),
                                            "candidates": [{"worldid": m.get("worldid"), "name": m.get("name")} for m in hits[:10]]}, started=started)
    if target is None and worldid is not None:
        # allow entering a known worldid even if it is not in the local list
        target = {"worldid": worldid, "name": ""}
    if target is None or target.get("worldid") is None:
        return _respond("mw_open_map", {"ok": False, "success": False,
                                        "error": _err("NOT_FOUND", "未找到匹配的本地地图（先用 mw_local_maps 查看）"),
                                        "available": [{"index": m.get("index"), "worldid": m.get("worldid"), "name": m.get("name")} for m in maps[:30]]}, started=started)
    wid = target.get("worldid")
    try:
        res = native_ops.dispatch("enter_map", {"worldid": wid, "confirm": True}, timeout_ms=6000)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_open_map", {"ok": False, "success": False,
                                        "error": _err("NATIVE_BRIDGE_UNAVAILABLE", str(e), retryable=True)}, started=started)
    if not (res.get("success") or res.get("ok")):
        res["ok"] = False
        res["success"] = False
        res["target"] = target
        return _respond("mw_open_map", res, started=started)
    out: dict[str, Any] = {
        "ok": True, "success": True, "worldid": wid, "name": target.get("name"), "accepted": True,
        "method": res.get("method"), "cur_world_before": res.get("cur_world"),
    }
    if wait_enter:
        tmo = max(500, min(int(timeout_ms), 30000))
        # "entered" means the target world is active AND we are actually in a play/edit mode:
        # getCurWorldId() can flip to the target while still on the home/download screen.
        cond = (
            "local ok, cur = pcall(function() return WorldArchiveMgr:getCurWorldId() end) "
            f"if not (ok and cur ~= nil and tostring(cur) == tostring({int(wid)})) then return false end "
            "local e = pcall(function() return IsUGCEditMode() end) "
            "local d = pcall(function() return IsUGCEditing() end) "
            "local r = pcall(function() return IsUGCRunning() end) "
            "return (e or d or r) and true or false"
        )
        try:
            wres = native_bridge.wait(cond, timeout_ms=tmo, interval_ms=200)
        except Exception as e:  # noqa: BLE001
            wres = {"ok": False, "stage": "transport", "error": str(e)}
        entered = bool(wres.get("satisfied"))
        out["entered"] = entered
        out["waited_ms"] = wres.get("waited_ms")
        out["attempts"] = wres.get("attempts")
        if not entered:
            out["timeout"] = True
            out["wait_detail"] = wres
            out["note"] = "进入请求已受理但未在超时内确认进入；可稍后用 mw_game_state / mw_native_wait 继续确认，避免重复调用。"
    else:
        out["entered"] = None
    return _respond("mw_open_map", out, started=started)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_session_bootstrap(world_id: int = 31024076992189, confirm: bool = False) -> Any:
    """【一键会话恢复】游戏崩溃/重启/桥失联后的单命令恢复链：拉起游戏(MicroMiniNew) → 注入原生桥 → API 登录（无 UI 点击，
    检测到登录按钮就绪即经 Lua API 点击，限 2 次防重复）→ API 进图编辑态。全程硬超时（总体 150s / 登录 60s / 进图 60s），
    每阶段耗时与失败原因以结构化 phases 返回决策层（LAUNCH_TIMEOUT / BRIDGE_NOT_READY / LOGIN_TIMEOUT /
    MAP_ENTER_TIMEOUT / UI_THREAD_BLOCKED），绝不无限盲等。已在目标地图编辑态时幂等跳过（already_in_map）。
    会离开当前世界，需 confirm=true。前置依赖：原生注入助手已运行（runtime/tools/start_native_bridge_admin.bat，
    需一次 UAC——安全中心禁止程序化提权，此步必须人工）。"""
    started = time.monotonic()
    if not confirm:
        return _respond("mw_session_bootstrap", {"ok": False, "success": False,
                      "error": _err("CONFIRM_REQUIRED", "会话恢复会拉起游戏并进入目标地图（离开当前世界），请确认后传 confirm=true")}, started=started)
    try:
        from .session_bootstrap import ensure_logged_in_map
        out = ensure_logged_in_map(int(world_id))
    except Exception as e:  # noqa: BLE001
        return _respond("mw_session_bootstrap", {"ok": False, "success": False,
                      "error": _err("BOOTSTRAP_FAILED", str(e))}, started=started)
    out["via"] = "mw_session_bootstrap"
    return _respond("mw_session_bootstrap", out, started=started)


@mcp.tool(annotations=RO)
def mw_game_state() -> Any:
    """【当前游戏状态快照】读取状态探针的当前采样：lobby(是否在大厅) / edit(是否 UGC 编辑模式) / editing / running /
    cur_world(当前世界 id) / world / player / loading，以及 samples / changes / last_change_ts / last_seq（对应状态流游标）。
    优先读内置 game 探针缓存；探针不可用时回退为一次性采集。需要更实时追踪时用 mw_native_stream 长轮询 state 事件。"""
    _native_auto("mw_game_state")
    try:
        wl = native_bridge.watch_list()
    except Exception:  # noqa: BLE001
        wl = None
    if isinstance(wl, dict):
        for w in wl.get("watches") or []:
            if w.get("name") == "game":
                return _respond("mw_game_state", {
                    "ok": True, "via": "native_bridge", "source": "watch:game",
                    **{k: w.get(k) for k in ("data", "samples", "changes", "last_change_ts", "last_seq", "ok")},
                })
    try:
        res = native_ops.dispatch("game_state", {}, timeout_ms=4000)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_game_state", {"ok": False, "success": False,
                                          "error": _err("NATIVE_BRIDGE_UNAVAILABLE", str(e), retryable=True)})
    state = res.get("state")
    return _respond("mw_game_state", {"ok": bool(res.get("success", True)), "via": "native_bridge",
                                      "source": "one_shot", "data": state})


# ============================================================================
# 7.8 路由执行通道（L1 程序快路径；T0=mw_brief 信息通道不变，本工具为 T1 执行层）
# ============================================================================
@mcp.tool(annotations=RW)
def mw_route_exec(intent: str, params_json: str = "", confirm: bool = False, brief_first: bool = True) -> Any:
    """【路由执行】按意图标签在 master asset table 上走程序化路由（tools/asset_router.py）：
    意图→配方→version_probe→precondition 校验（brief.map_state）→执行→postcondition 断言。
    intent 可为逗号分隔标签（如 "map_create,model_insert"）或配方 id。
    params_json 为配方参数 JSON 字符串（如 map_create_insert 的 {"world_type":1,"model_path":"..."}）。
    返回契约结果 {status, route, steps, verify, escalate, elapsed_ms}：非 completed 必带 escalate
    （capability_gap/version_drift/precondition_failed/confirm_required），LLM 只读 status+escalate 即可决策。
    创建类配方（confirm_required）需 confirm=True。brief_first=True 时自动装配 brief 作为 precondition 输入。"""
    _native_auto("mw_route_exec")
    sys_path = str(Path(__file__).resolve().parent.parent / "tools")
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    try:
        import asset_router as ar  # type: ignore
    except Exception as e:  # noqa: BLE001
        return _respond("mw_route_exec", {"ok": False, "status": "failed",
                                          "error": _err("ROUTER_UNAVAILABLE", f"{type(e).__name__}: {e}", retryable=False)})
    params: dict[str, Any] = {}
    if params_json.strip():
        try:
            params = json.loads(params_json)
        except json.JSONDecodeError as e:
            return _respond("mw_route_exec", {"ok": False, "status": "precondition_failed",
                                              "error": _err("BAD_PARAMS_JSON", str(e), retryable=True)})
    brief_state = None
    if brief_first:
        try:
            from minworld_mcp import brief as _brief
            brief_state = _brief.build_brief()
        except Exception as e:  # noqa: BLE001
            brief_state = {"map_state": {}, "brief_error": str(e)[:120]}
    res = ar.run(intent, params, confirm=confirm, brief_state=brief_state)
    return _respond("mw_route_exec", {"ok": res.get("status") == "completed", **res})


# ============================================================================
# 7.9 MCP 侧审计日志查询（本地 audit.jsonl）
# ============================================================================
def _read_audit_tail(limit: int = 50, tool: str = "", only_failed: bool = False, max_bytes: int = 512 * 1024) -> list[dict[str, Any]]:
    p = RUNTIME_DIR / "logs" / "audit.jsonl"
    if not p.exists():
        return []
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # first line may be a partial record
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        if len(out) >= limit:
            break
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if tool and rec.get("tool") != tool:
            continue
        if only_failed and rec.get("ok", True) and not rec.get("isError"):
            continue
        out.append(rec)
    out.reverse()
    return out


@mcp.tool(annotations=RO)
def mw_mcp_audit_log(limit: int = 50, tool: str = "", only_failed: bool = False) -> Any:
    """【可查询日志】查询 MCP 侧工具调用审计（runtime/logs/audit.jsonl）：每次工具调用的 ts / tool / ok / isError / elapsed_ms / detail(含 error_code)。
    tool 过滤工具名；only_failed=true 只看失败调用；limit 1..500（返回最近 N 条，按时间升序）。"""
    try:
        lim = max(1, min(int(limit), 500))
    except Exception:
        lim = 50
    recs = _read_audit_tail(limit=lim, tool=tool, only_failed=only_failed)
    return _respond("mw_mcp_audit_log", {
        "ok": True, "count": len(recs), "audit_path": str(RUNTIME_DIR / "logs" / "audit.jsonl"), "logs": recs,
    })


# ============================================================================
# 8. 配置
# ============================================================================
@mcp.tool(annotations=RO)
def mw_get_config() -> Any:
    """查看 MCP 当前配置（不含敏感 token 明文，仅报告是否已设置）。"""
    cfg = dict(get_config())
    tok = str(cfg.get("http_token") or "")
    cfg["http_token_set"] = bool(tok)
    if tok:
        cfg.pop("http_token", None)
    return _respond("mw_get_config", {"ok": True, **cfg})


@mcp.tool(annotations=IDEM)
def mw_update_config(updates: dict[str, Any]) -> Any:
    """更新持久化配置（白名单校验键名/类型/范围）。环境变量 MW_BRIDGE_DIR 等仍优先于磁盘配置。"""
    return _safe_call("mw_update_config", update_config, updates)


# ============================================================================
# Streamable HTTP 安全启动：非回环强制 Bearer Token + Host 头校验
# ============================================================================
def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1")


class _HttpSecurityGuard:
    """纯 ASGI 中间件：Bearer Token 鉴权 + Host 头白名单（防局域网未授权调用与 DNS Rebinding）。"""

    def __init__(self, app, token: str, allowed_hosts: set[str]):
        self.app = app
        self.token = token
        self.allowed_hosts = {h.lower() for h in allowed_hosts}

    async def _reject(self, send, status: int, message: str):
        body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        host_val = headers.get(b"host", b"").decode("latin1").lower()
        host_only = host_val.split(":")[0]
        if self.allowed_hosts and host_val not in self.allowed_hosts and host_only not in ("127.0.0.1", "localhost"):
            await self._reject(send, 403, "Forbidden Host header")
            return
        auth = headers.get(b"authorization", b"").decode("latin1")
        if not self.token or auth != f"Bearer {self.token}":
            await self._reject(send, 401, "Unauthorized: missing or invalid Bearer token")
            return
        await self.app(scope, receive, send)


def main(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765, token: str | None = None) -> None:
    # Keep the native bridge injected automatically (game restarts / first call) when the
    # elevated helper is alive; disabled with MW_AUTO_INJECT=0. Never blocks startup.
    try:
        native_bridge.start_auto_watch()
    except Exception:  # noqa: BLE001
        pass
    if transport in ("streamable-http", "sse"):
        mcp.settings.host = host
        mcp.settings.port = port
    if transport == "streamable-http":
        tok = token or os.environ.get("MW_MCP_HTTP_TOKEN") or str(get_config().get("http_token") or "")
        if not _is_loopback_host(host) and not tok:
            raise ValueError(
                f"安全策略拒绝在非回环地址 {host} 上启动无鉴权的 Streamable HTTP MCP（局域内任何人都能执行 Lua/操控角色）。"
                "请设置环境变量 MW_MCP_HTTP_TOKEN（或 --token / config http_token），或改用 127.0.0.1。"
            )
        if tok:
            import uvicorn
            app = mcp.streamable_http_app()
            allowed = {f"{host}:{port}", f"{host}", f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
            guarded = _HttpSecurityGuard(app, token=tok, allowed_hosts=allowed)
            cfg = uvicorn.Config(guarded, host=host, port=port, log_level=mcp.settings.log_level.lower())
            asyncio.run(uvicorn.Server(cfg).serve())
            return
    mcp.run(transport=transport)  # type: ignore[arg-type]
