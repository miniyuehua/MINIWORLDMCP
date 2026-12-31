"""Standard MCP Server exposing MiniWorld automation tools (stdio / Streamable HTTP).

Contract conventions (aligned with production MCP servers):
- structuredContent is the authoritative machine-readable result; text block is a readable summary for large payloads.
- Business rejections (INVALID_PARAMS, NOT_FOUND, CONFIRM_REQUIRED, STALE_REF, EXEC_FAILED...) return isError=False with
  success=false and a structured error{code,message,outcome,retryable}.
- Transport failures (BRIDGE_OFFLINE, TIMEOUT) are reported with clear codes; timeouts carry outcome="unknown" and
  retryable=false so AI never blindly retries non-idempotent mutations. Health tools (mw_ping / mw_bridge_status) keep
  offline responses as normal results (isError=False) for convenient diagnostics.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from . import fgui_client, input_helper, launcher, native_bridge, native_ops, official_bridge, official_mcp, script_bootstrap, winops
from .bridge import BridgeError, BridgeOfflineError, BridgeTimeoutError, FileBridge
from .config import RUNTIME_DIR, get_config, get_lua_script, update_config
from .importer import load_profile, run_full_import, save_profile
from .model_tools import (
    candidate_model_strings,
    find_new_model_candidates,
    prepare_model_package,
    snapshot_model_files,
)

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
        "迷你世界 3D 模型与场景自动化标准 MCP。"
        "【主 IO 通道：注入式原生桥（127.0.0.1，不依赖 7800）】开发者/编辑模式下 mw_native_status 查看；"
        "注入是【自动】的：只要运行过 tools/start_native_bridge_admin.bat（一次 UAC，助手保持在线），"
        "MCP 启动时的后台监视器以及 mw_lua_run / 各玩法工具在发现桥不在线时会自动注入，游戏重启后也会自动重新注入，无需手动调用 mw_native_inject（它仅作强制重注入用）。"
        "注入后：mw_lua_run / mw_native_lua 在游戏 LuaJIT 状态同步执行并返回结构化 JSON（毫秒级）；"
        "mw_player_* / mw_notify / mw_block_place_blocks / mw_model_* / mw_item_* / mw_probe_* 走原生桥通道（无需 7800）；"
        "mw_native_session 是持久变量 REPL，mw_native_batch 一次往返执行多段 Lua，mw_native_api 反射枚举 _G/World 等接口（替代 7800 自省）；"
        "mw_native_logs / mw_mcp_audit_log 查询可观测日志（游戏侧操作时间线 + MCP 工具调用审计），mw_native_log_event 可写自定义标记；"
        "【状态流（不是静态反馈）】内置 game 探针每 500ms 采样 lobby/edit/editing/running/cur_world/world/player/loading，"
        "变化时发 state 事件；用 mw_game_state 读当前快照，mw_native_stream(since, wait_ms, types='state') 长轮询等待下一次变化，"
        "mw_native_wait(code, timeout_ms) 阻塞直到 Lua 条件为真，mw_native_watch(action='add'|'list'|'remove') 订阅任意自定义 Lua 状态；"
        "【无需点 UI 打开地图】mw_local_maps 列出本机地图（WorldArchiveMgr:getMyWorldList），mw_open_map(worldid 或 index 或 name_contains, confirm=true) "
        "直接调用 WorldArchiveMgr:requestEnterWorld 进入地图并等待 IsUGCEditMode/cur_world 确认；"
        "mw_native_capabilities 查看桥版本与能力。"
        "【补充通道：游戏内置 7800 官方 MCP（非官方公开端口，可能随版本更新变化，仅作编辑器数据模型补充）】"
        "http://127.0.0.1:7800/mcp：状态用 mw_7800_status；资源/脚本清单用 mw_7800_resources；"
        "预制体/节点/组件/属性用 mw_7800_prefabs / mw_7800_node / mw_7800_component / mw_7800_property_set；"
        "UI 工程用 mw_7800_ui；蓝图用 mw_7800_blueprints；写脚本用 mw_7800_script_set；未封装的原始工具用 mw_official_mcp_call。"
        "7800 不可用时 mw_lua_run 会回退为 7800 提交式（只返回提交确认）；原生桥始终是首选。"
        "旧的文件桥（Lua 桥）在当前客户端版本沙盒无 IO、已离线，仅保留兼容。"
        "【坐标体系约定】四套显式坐标空间，绝不混用："
        "1) fgui：FGUI 引擎根逻辑坐标（GRoot 宽高空间，不受 DPI 与窗口分辨率影响），优先用 mw_fgui_find(text=...) 按按钮文字定位，"
        "再用 mw_fgui_act(op='click', ref=...) 在 Lua 内部 simulateClick（绕过 Windows UIPI 管理员权限限制，绝不盲点坐标）；"
        "2) client_px：Win32 客户区物理像素（本服务已启用 Per-Monitor DPI V2），mw_ui_screenshot 返回的客户区截图上的像素坐标"
        "可直接用 mw_ui_click(x=px, y=py, normalized=False, space='client_px') 零误差点击；"
        "3) screen_px：Windows 屏幕物理像素（多显示器原点在主屏左上）；"
        "4) world / block：游戏三维世界浮点坐标（Y 向上、角色脚底基准）与方块格整数坐标（格中心=bx+0.5,by+0.5,bz+0.5），"
        "用 mw_world_coords 换算与相对朝向偏移，用 mw_axis_marker 放置红X绿Y蓝Z三色轴标定模型尺寸/原点。"
        "【结果契约】结构化数据在 structuredContent；业务失败 isError=false 且 success=false，查看 error.code 修正参数；"
        "超时（error.code=TIMEOUT）代表 outcome=unknown、retryable=false，调用方重试非幂等操作前必须先查询状态，避免重复生成。"
        "【模型导入】mw_model_prepare_package 离线打包 -> mw_model_import_auto 全自动导入（优先 FGUI 语义点击）-> "
        "mw_model_set / mw_model_attach 挂载验证。"
    ),
)


# ============================================================================
# 统一响应封装、结构化错误与审计日志
# ============================================================================
def _bridge() -> FileBridge:
    return FileBridge()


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


def _respond(tool_name: str, data: dict[str, Any], is_error: bool = False, images: list[ImageContent] | None = None,
             started: float | None = None, audit_detail: dict[str, Any] | None = None) -> CallToolResult:
    elapsed = (time.monotonic() - started) * 1000.0 if started is not None else 0.0
    if audit_detail is None and isinstance(data.get("error"), dict):
        audit_detail = {"error_code": data["error"].get("code")}
    _audit(tool_name, bool(data.get("ok", data.get("success", True))) and not is_error, is_error, elapsed, audit_detail)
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


def _call_bridge(tool_name: str, action: str, params: dict[str, Any] | None = None, timeout: float | None = None,
                 health_check: bool = False) -> CallToolResult:
    started = time.monotonic()
    try:
        res = _bridge().call(action, params or {}, timeout=timeout)
    except BridgeOfflineError as e:
        data = {
            "ok": False, "success": False, "offline": True,
            "error": _err("BRIDGE_OFFLINE", f"{e} UGC3.0 沙盒无文件 IO，文件桥离线；请改用原生桥（mw_native_status / mw_native_inject）。"
                                         "仅旧版非 UGC3.0 地图才可通过 mw_bridge_get_script 安装文件桥脚本。", retryable=False),
        }
        return _respond(tool_name, data, is_error=False, started=started)
    except BridgeTimeoutError as e:
        data = {
            "ok": False, "success": False,
            "error": _err("TIMEOUT", str(e), outcome="unknown", retryable=False),
        }
        return _respond(tool_name, data, is_error=True, started=started)
    except Exception as e:
        data = {"ok": False, "success": False, "error": _err("INTERNAL_ERROR", f"{type(e).__name__}: {e}", retryable=False)}
        return _respond(tool_name, data, is_error=True, started=started)

    data, biz_failed = _normalize_biz_result(res)
    return _respond(tool_name, data, is_error=False, started=started)


def _native_or_bridge(tool_name: str, action: str, params: dict[str, Any] | None = None, timeout_ms: int = 5000,
                      timeout: float | None = None) -> CallToolResult:
    """Run a gameplay op through the injected native bridge only (no dead file-bridge fallback).

    UGC3.0 sandbox scripts have no file IO, so the legacy file bridge is permanently offline there;
    falling back to it only produces misleading guidance and doubles diagnosis cost.
    """
    started = time.monotonic()
    try:
        res = native_ops.dispatch(action, params or {}, timeout_ms=timeout_ms)
    except native_ops.NativeBridgeUnavailable as e:
        data = {
            "ok": False, "success": False, "offline": True,
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE",
                          f"该玩法操作依赖注入的原生桥（127.0.0.1:7801）：{e}；"
                          "请先以管理员身份运行 tools/start_native_bridge_admin.bat 并启动游戏，"
                          "再用 mw_native_status / mw_native_inject 恢复。UGC3.0 沙盒无文件 IO，文件桥离线，已不再回退。",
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
        data = {"ok": False, "success": False, "error": _err("INVALID_PARAMS", f"{type(e).__name__}: {e}", retryable=False)}
        return _respond(tool_name, data, is_error=False, started=started)


def _img_content(png_bytes: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(png_bytes).decode("ascii"), mimeType="image/png")


# ============================================================================
# 1. 桥接与生命周期
# ============================================================================
@mcp.tool(annotations=RO)
def mw_bridge_status() -> Any:
    """检查 Lua 桥是否在线（beacon 心跳新鲜度），报告游戏窗口客户区几何与当前 MCP 管理员权限/DPI 感知状态。"""
    try:
        res = _bridge().status()
    except Exception as e:
        res = {"online": False, "error": str(e)}
    res["python_is_admin"] = winops.python_is_admin()
    res["process_dpi_aware"] = winops.DPI_AWARE
    try:
        hwnd = winops.find_game_window()
        res["window_geometry"] = winops.get_client_geometry(hwnd)
    except Exception as e:
        res["window_geometry"] = {"available": False, "note": str(e)}
    return _respond("mw_bridge_status", {"ok": True, **res})


@mcp.tool(annotations=RO)
def mw_bridge_get_script(auto_copy: bool = True, include_code: bool = False) -> Any:
    """生成旧版文件桥 Lua 脚本（含 FGUI 内部点击与三套坐标转换），默认复制到剪贴板。

    注意：UGC3.0 沙盒无文件 IO，此脚本在 UGC3.0 地图下离线；请改用原生注入桥（mw_native_status / mw_native_inject）。仅旧版非 UGC3.0 地图适用。
    """
    script = get_lua_script()
    out_path = RUNTIME_DIR / "mw_bridge_rendered.lua"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(script, encoding="utf-8")
    copied, err = False, None
    if auto_copy:
        try:
            winops.set_clipboard_text(script)
            copied = True
        except Exception as e:
            err = str(e)
    res: dict[str, Any] = {
        "ok": True, "script_path": str(out_path), "bridge_dir": str(_bridge().bridge_dir).replace("\\", "/"),
        "clipboard_copied": copied, "clipboard_error": err, "lines": script.count("\n") + 1,
        "ugc3_warning": "UGC3.0 沙盒无文件 IO，文件桥离线；UGC3.0 地图请用原生注入桥：先以管理员运行 tools/start_native_bridge_admin.bat，再用 mw_native_status / mw_native_inject。以下命令仅适用于旧版非 UGC3.0 地图。",
        "bootstrap_steps": [
            "（仅旧版非 UGC3.0 地图）1. 打开一张经典创作地图。",
            "2. 点击右上角脚本图标创建【世界节点脚本】，删除模板代码，Ctrl+V 粘贴剪贴板脚本。",
            "3. 保存并运行/进入地图（脚本会在世界启动时自动运行）。",
            "4. 看到聊天框提示 [MiniWorld MCP] 桥接已启动 后，调用 mw_ping 验证在线；调用 mw_fgui_probe 确认 FGUI 内部点击能力。",
        ],
    }
    if include_code:
        res["script_text"] = script
    return _respond("mw_bridge_get_script", res)


@mcp.tool(annotations=RO)
def mw_ping() -> Any:
    """测试游戏内 Lua 通道连通性：原生桥在线时返回 pong/host_uin（via=native_bridge）；离线时返回 offline=true 与 NATIVE_BRIDGE_UNAVAILABLE 结构化指引（不再回退 UGC3.0 下离线的文件桥）。"""
    return _native_or_bridge("mw_ping", "ping", {}, timeout=10)


@mcp.tool(annotations=LUA_EXEC)
def mw_lua_exec(code: str, timeout: float = 30.0, confirm: bool = False) -> Any:
    """在游戏 Lua 沙盒执行任意 Lua 代码并返回 return 值。属于高权限能力，需传 confirm=true 确认执行。"""
    if not confirm:
        return _respond("mw_lua_exec", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_lua_exec 可在游戏内执行任意 Lua 代码，请确认代码安全后传 confirm=true 调用", retryable=False),
        })
    return _call_bridge("mw_lua_exec", "lua", {"code": code}, timeout=timeout)


@mcp.tool(annotations=LUA_EXEC)
def mw_lua_run(code: str, uiid: str = official_bridge.RUNNER_UIID, confirm: bool = False) -> Any:
    """【Lua 执行 · 主通道】把一段 Lua 代码交给游戏执行并取回返回值。

    执行通道按优先级自动选择：
    1) 原生桥（injected mw_bridge.dll，127.0.0.1 结构化端口，**不依赖 7800**）：直接在游戏自己的 LuaJIT 状态里运行，
       **同步返回完整结果** {"ok":true,"count":n,"results":[...],"via":"native_bridge"}（任意长度、结构化 JSON、毫秒级）；
    2) 未注入时回退到 7800 提交式：create_script_component 原地重写脚本组件 mw_mcp_runner 触发 OnStart 执行，
       只返回提交确认（runtime_started 等），**不回读返回值**。
    若提权助手在线，本工具在首次调用时也会自动注入原生桥（无需手动 mw_native_inject）。
    code 为 Lua 片段（可多返回值，用 `return ...`）。高权限能力，必须 confirm=true。
    """
    if not confirm:
        return _respond("mw_lua_run", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_lua_run 可在游戏内执行任意 Lua 代码，请确认代码安全后传 confirm=true 调用", retryable=False),
        })
    started = time.monotonic()
    native = native_bridge.try_lua(code)
    if native is not None:
        native["success"] = bool(native.get("ok"))
        return _respond("mw_lua_run", native, started=started)
    return _safe_call("mw_lua_run", official_bridge.lua_run, code, uiid=uiid)


@mcp.tool(annotations=RO)
def mw_probe_environment() -> Any:
    """探测游戏 Lua 环境：关键全局绑定类型（io/loadstring/World/Player/Actor/Block 等）与主机 UIN；原生桥在线时走原生通道。"""
    return _native_or_bridge("mw_probe_environment", "probe", {}, timeout=15)


@mcp.tool(annotations=RO)
def mw_probe_lua_import_bindings() -> Any:
    """探测当前客户端 Lua 沙盒是否暴露内部模型导入函数绑定。"""
    return _native_or_bridge("mw_probe_lua_import_bindings", "probe_import_bindings", {}, timeout=15)


# ============================================================================
# 2. 玩家、世界、方块、预制体
# ============================================================================
@mcp.tool(annotations=RO)
def mw_player_get_pos(target: str = "host_player") -> Any:
    """获取玩家/对象世界坐标（world 空间浮点，脚底位置）；原生桥在线时走原生通道（无需 7800）。"""
    return _native_or_bridge("mw_player_get_pos", "player_pos", {"target": target})


@mcp.tool(annotations=RW)
def mw_player_teleport(x: float, y: float, z: float, target: str = "host_player") -> Any:
    """传送玩家/对象到指定三维世界坐标 (x, y, z)；原生桥在线时走原生通道。"""
    return _native_or_bridge("mw_player_teleport", "teleport", {"x": x, "y": y, "z": z, "target": target})


@mcp.tool(annotations=RW)
def mw_spawn_prefab(
    prefab_id: str | int | None = None, object_type: int | str | None = "Mob",
    x: float = 0, y: float = 0, z: float = 0, num: int = 1,
    asset_id: str | None = None, world_id: int | None = None, trigger: bool = False,
) -> Any:
    """在世界坐标生成预制体/生物对象并返回 objids（非幂等，超时后重试前请先确认是否已生成）。"""
    return _native_or_bridge("mw_spawn_prefab", "spawn_prefab", {
        "prefab_id": prefab_id, "object_type": object_type, "x": x, "y": y, "z": z,
        "num": num, "asset_id": asset_id, "world_id": world_id, "trigger": trigger,
    }, timeout_ms=8000, timeout=40)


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
    因此带色写入以“该格非空且与放置前不同”判定成功并计入 recolored，实际 id 可用 mw_block_get 读回。"""
    started = time.monotonic()
    try:
        res = native_ops.place_blocks(blocks=blocks, box=box, blockid=blockid, color=color, face=face,
                                      batch_per_tick=batch_per_tick, mode=mode, verify=verify)
        res.setdefault("via", "native_bridge")
        return _respond("mw_block_place_blocks", res, started=started)
    except native_ops.NativeBridgeUnavailable as e:
        return _respond("mw_block_place_blocks", {
            "ok": False, "success": False, "offline": True,
            "error": _err("NATIVE_BRIDGE_UNAVAILABLE", f"方块读写走原生注入桥（官方 UGC Block 服务只在游戏进程内可取）：{e}；"
                          "请先 mw_native_status / mw_native_inject。文件桥在 UGC3.0 沙盒不可用，已不再回退。",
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
    """删除方块（官方 Block:DestroyBlock）：blocks=[{x,y,z}] 或 box；drop=是否掉落物品；verify=true 回读确认变为空气。破坏性操作，需 confirm=true。"""
    if not confirm:
        return _respond("mw_block_remove_blocks", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_block_remove_blocks 会删除世界上的方块，请传 confirm=true 确认", retryable=False),
        })
    started = time.monotonic()
    try:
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
    """查询批量方块任务进度（total/done/failed/finished）。原生桥任务在 MCP 进程内跟踪；找不到时回退旧 FileBridge。"""
    started = time.monotonic()
    js = native_ops.job_status(job_id)
    if js.get("found"):
        return _respond("mw_job_status", {**js, "via": "native_bridge"}, started=started)
    return _call_bridge("mw_job_status", "job_status", {"job_id": job_id})


@mcp.tool(annotations=RW)
def mw_notify(msg: str) -> Any:
    """在游戏内发送系统聊天消息。"""
    return _native_or_bridge("mw_notify", "notify", {"msg": msg})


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
    return _native_or_bridge("mw_model_set", "set_model", {
        "target": target, "candidates": cand_list, "method": method, "enable_custom": enable_custom,
    }, timeout_ms=8000, timeout=45)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_model_recover(target: str = "host_player", confirm: bool = False) -> Any:
    """恢复角色初始外观模型（会覆盖当前自定义外观，需 confirm=true）。"""
    if not confirm:
        return _respond("mw_model_recover", {"ok": False, "success": False, "error": _err("CONFIRM_REQUIRED", "恢复初始模型会覆盖当前外观，请传 confirm=true 确认")})
    return _native_or_bridge("mw_model_recover", "recover_model", {"target": target})


@mcp.tool(annotations=RW)
def mw_model_attach(
    model: str, target: str = "host_player", bone_name: str = "",
    pos: dict[str, float] | None = None, scale: dict[str, float] | None = None, rotate: dict[str, float] | None = None,
    part_name: str = "", anchor_id: int | None = None, part_type: int = 0,
) -> Any:
    """给角色骨骼/挂点添加模型子部件（局部坐标 pos 单位米、rotate 角度制、scale 倍率）。"""
    p: dict[str, Any] = {"model": model, "target": target, "part_type": part_type}
    if bone_name:
        p.update({"bone_name": bone_name, "pos": pos, "scale": scale, "rotate": rotate, "part_name": part_name or None})
    else:
        p.update({"anchor_id": anchor_id if anchor_id is not None else 0})
    return _native_or_bridge("mw_model_attach", "attach_model", p, timeout_ms=8000, timeout=30)


@mcp.tool(annotations=DESTRUCTIVE)
def mw_model_remove_part(target: str = "host_player", part_name: str = "", bone_name: str = "", index: int = 0) -> Any:
    """移除指定挂点子部件。"""
    return _native_or_bridge("mw_model_remove_part", "remove_model_part", {
        "target": target, "part_name": part_name or None, "bone_name": bone_name or None, "index": index,
    })


@mcp.tool(annotations=RW)
def mw_model_play_anim(anim: str, speed: float = 1.0, loop: bool = False, target: str = "host_player") -> Any:
    """播放模型动画。"""
    return _native_or_bridge("mw_model_play_anim", "play_anim", {"anim": anim, "speed": speed, "loop": loop, "target": target})


@mcp.tool(annotations=RW)
def mw_item_add_part(
    inst_id: int, model: str, part_name: str = "part1", bone_name: str = "muzzle",
    offset: dict[str, float] | None = None, rot: dict[str, float] | None = None, scale: dict[str, float] | None = None,
) -> Any:
    """给道具实例动态添加模型子部件（Item:AddSubModelPart）。"""
    return _native_or_bridge("mw_item_add_part", "item_add_part", {
        "inst_id": inst_id, "model": model, "part_name": part_name, "bone_name": bone_name,
        "offset": offset, "rot": rot, "scale": scale,
    })


@mcp.tool(annotations=DESTRUCTIVE)
def mw_item_del_part(inst_id: int, part_name: str = "", index: int = 1) -> Any:
    """删除道具实例上的模型子部件。"""
    return _native_or_bridge("mw_item_del_part", "item_del_part", {"inst_id": inst_id, "part_name": part_name or None, "index": index})


# ============================================================================
# 4. 外部模型资源包制作与全自动导入
# ============================================================================
@mcp.tool(annotations=RO)
def mw_model_prepare_package(
    input_path: str, package_format: str = "auto", target_height: float | None = 2.0, flip_z: bool = False,
) -> Any:
    """离线把 .glb/.obj/.fbx 转成可导入资源包（GLB/OBJ 转扁平 OBJ+PNG zip；FBX 直传；脚底对齐 y=0）。"""
    return _safe_call("mw_model_prepare_package", prepare_model_package, input_path, package_format=package_format, target_height=target_height, flip_z=flip_z)


@mcp.tool(annotations=RW)
def mw_model_import_auto(
    input_path: str = "", package_format: str = "auto", target_height: float | None = 2.0, flip_z: bool = False,
    mode: str = "auto", ui_steps: list[dict[str, Any]] | None = None,
    apply_after: bool = False, target: str = "host_player", model_str: str = "", asset_id: str = "",
) -> Any:
    """全自动外部模型导入：打包 -> Lua 绑定探测 -> FGUI 语义点击（优先，绕开 UIPI）/DPI 精确像素点击 -> 对话框自动填路径 -> ID 捕获与 Lua 试挂载。"""
    return _safe_call("mw_model_import_auto", run_full_import, input_path, package_format=package_format, target_height=target_height,
                      flip_z=flip_z, mode=mode, ui_steps=ui_steps, apply_after=apply_after, target=target,
                      model_str=model_str or None, asset_id=asset_id or None)


@mcp.tool(annotations=RO)
def mw_model_discover_candidates(since_ts: float = 0.0) -> Any:
    """扫描本地自定义模型目录，提取新导入/修改资源的候选 modelStr。"""
    snap = snapshot_model_files()
    before = {p: meta for p, meta in snap.items() if meta[0] < since_ts} if since_ts > 0 else {}
    return _safe_call("mw_model_discover_candidates", find_new_model_candidates, before)


@mcp.tool(annotations=IDEM)
def mw_save_import_profile(
    before_file_dialog: list[dict[str, Any]], after_file_dialog: list[dict[str, Any]] | None = None,
    copy_id_steps: list[dict[str, Any]] | None = None, import_wait_sec: float = 5.0,
) -> Any:
    """保存标定后的导入步骤（推荐存 action=fgui_click, text=按钮文字 的语义步骤；兼容客户区坐标步骤）。"""
    prof = load_profile()
    prof["calibrated"] = True
    prof["before_file_dialog"] = before_file_dialog
    if after_file_dialog is not None:
        prof["after_file_dialog"] = after_file_dialog
    if copy_id_steps is not None:
        prof["copy_id_steps"] = copy_id_steps
    prof["import_wait_sec"] = import_wait_sec
    path = save_profile(prof)
    return _respond("mw_save_import_profile", {"ok": True, "profile_path": str(path), "calibrated": True})


@mcp.tool(annotations=RO)
def mw_official_tool(module: str, tool_name: str = "", args: dict[str, Any] | None = None) -> Any:
    """桥接客户端内置官方 Lua 工具模块（luascript.ugc.mcp.tools.*，如 ResourceAssetTools / AssetCreationTools），模块缺失时返回 TOOL_UNAVAILABLE。"""
    return _call_bridge("mw_official_tool", "official_tool", {"module": module, "tool_name": tool_name, "args": args or {}}, timeout=40)


# ============================================================================
# 5. FGUI 引擎内 UI 驱动（语义坐标，绕开 UIPI 与像素误差）
# ============================================================================
@mcp.tool(annotations=RO)
def mw_fgui_probe() -> Any:
    """探测游戏内 FGUI 根节点（尺寸、逻辑坐标空间）、simulateClick 内部点击能力、相机投影与资源管理单例可用性。"""
    return _call_bridge("mw_fgui_probe", "ui_probe", {}, timeout=15)


@mcp.tool(annotations=RO)
def mw_fgui_snapshot(max_depth: int = 6, max_nodes: int = 250, filter: str = "all", root: str = "all") -> Any:
    """读取 FGUI 界面树快照。每个节点含 ref/path/name/cls/text 及 fgui 逻辑矩形 rect(x,y,w,h) 和中心 center；ref 跨界面失效时返回 STALE_REF 而绝不误点。"""
    return _call_bridge("mw_fgui_snapshot", "ui_snapshot", {"max_depth": max_depth, "max_nodes": max_nodes, "filter": filter, "root": root}, timeout=20)


@mcp.tool(annotations=RO)
def mw_fgui_find(name: str = "", text: str = "", cls: str = "", path: str = "", limit: int = 50, root: str = "all") -> Any:
    """按按钮文字 text、名称 name、类名 cls 在 FGUI 树中查找控件（纯子串匹配），返回可直接传给 mw_fgui_act 的 target 对象。"""
    return _call_bridge("mw_fgui_find", "ui_find", {"name": name or None, "text": text or None, "cls": cls or None, "path": path or None, "limit": limit, "root": root}, timeout=15)


@mcp.tool(annotations=RO)
def mw_fgui_hit(x: float, y: float, root: str = "GRoot") -> Any:
    """命中测试：给定 FGUI 逻辑坐标 (x, y)，返回真实点击会命中的最上层 FGUI 节点。"""
    return _call_bridge("mw_fgui_hit", "ui_hit", {"x": x, "y": y, "root": root}, timeout=15)


@mcp.tool(annotations=RW)
def mw_fgui_act(
    op: str = "click", target: dict[str, Any] | None = None, ref: str = "", path: str = "",
    text: str = "", method: str = "", event: str = "", confirm: bool = False,
) -> Any:
    """在 Lua 引擎内部直接操作 FGUI 控件（无需鼠标移动、绕开 Windows UIPI）：op=click(simulateClick)|set(输入文本+事件)|focus|back|invoke|emit。敏感词或危险方法需 confirm=true。"""
    t = target or ({k: v for k, v in {"ref": ref or None, "path": path or None}.items() if v} if (ref or path) else None)
    return _call_bridge("mw_fgui_act", "ui_act", {
        "op": op, "target": t, "text": text, "method": method or None, "event": event or None, "confirm": confirm,
    }, timeout=20)


@mcp.tool(annotations=RO)
def mw_ui_coord_convert(x: float, y: float, space: str = "fgui") -> Any:
    """精确坐标互转：fgui(FGUI逻辑坐标) / client_px(客户区物理像素) / screen_px(屏幕物理像素)，返回三套完整数值与换算参数。"""
    started = time.monotonic()
    geo: dict[str, Any] = {}
    try:
        hwnd = winops.find_game_window()
        geo = winops.get_client_geometry(hwnd)
    except Exception as e:
        geo = {"error": str(e), "client_origin_screen": [0, 0], "client_size": [0, 0]}
    cw, ch = geo.get("client_size", [0, 0])
    ox, oy = geo.get("client_origin_screen", [0, 0])
    if geo.get("iconic"):
        # 最小化时用正常外框估算尺寸供逻辑换算（截图与 OS 点击仍需恢复窗口）
        wn = geo.get("window_rect_normal", [0, 0, 0, 0])
        cw, ch = wn[2], wn[3]
    try:
        res = _bridge().call("ui_coord_convert", {"x": x, "y": y, "space": space, "client_w": cw, "client_h": ch, "client_origin_x": ox, "client_origin_y": oy}, timeout=15)
    except Exception as e:
        res = {"success": False, "error": str(e)}
    data, _ = _normalize_biz_result(res)
    data["window_geometry"] = geo
    return _respond("mw_ui_coord_convert", data, started=started)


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


@mcp.tool(annotations=RO)
def mw_ui_shot(mark_text: str = "", mark_cls: str = "", use_engine: bool = True) -> Any:
    """增强截图：优先用引擎内 Snapshot 截图（不可用时回退 DPI 感知客户区截图）；可传 mark_text 把匹配控件在图上画编号框返回（视觉定位神器）。"""
    started = time.monotonic()
    bridge = _bridge()
    marks = None
    if mark_text or mark_cls:
        try:
            marks = fgui_client.find_nodes(bridge, {"text": mark_text or None, "cls": mark_cls or None}, limit=20)
        except Exception:
            marks = None
    try:
        png_bytes, meta = fgui_client.capture_game_screenshot(bridge, mark_targets=marks, try_engine=use_engine)
    except Exception as e:
        return _respond("mw_ui_shot", {"ok": False, "success": False, "error": _err("EXEC_FAILED", f"截图失败: {e}（若窗口最小化请恢复窗口或使用 Lua 桥）")}, is_error=False, started=started)
    out = {"ok": True, **{k: v for k, v in meta.items() if k != "client_geometry" or meta.get("marks")}}
    if meta.get("client_geometry"):
        out["dpi_scale"] = meta["client_geometry"].get("dpi_scale")
    return _respond("mw_ui_shot", out, images=[_img_content(png_bytes)], started=started)


@mcp.tool(annotations=RW)
def mw_ui_click(x: float, y: float, normalized: bool = True, button: str = "left", clicks: int = 1,
                hwnd: int = 0, space: str = "client_px") -> Any:
    """Windows 鼠标点击（SendInput 注入并回读光标核验）：space=client_px（默认，对应截图物理像素）| window_px | screen_px | fgui（自动经 Lua 桥转客户区像素）。"""
    def _do() -> dict[str, Any]:
        use_hwnd = hwnd or None
        if space == "fgui":
            w = use_hwnd or winops.find_game_window()
            geo = winops.get_client_geometry(w)
            cw, ch = geo["client_size"]
            ox, oy = geo["client_origin_screen"]
            conv = _bridge().call("ui_coord_convert", {"x": x, "y": y, "space": "fgui", "client_w": cw, "client_h": ch, "client_origin_x": ox, "client_origin_y": oy}, timeout=15)
            cx = conv["client_px"]["x"]
            cy = conv["client_px"]["y"]
            r = winops.click_at(hwnd=w, x=cx, y=cy, normalized=False, button=button, clicks=clicks, space="client_px")
            r["converted_from_fgui"] = {"x": x, "y": y}
            return r
        return winops.click_at(hwnd=use_hwnd, x=x, y=y, normalized=normalized, button=button, clicks=clicks, space=space)
    return _safe_call("mw_ui_click", _do)


@mcp.tool(annotations=RW)
def mw_ui_hotkey(combo: str, hwnd: int = 0) -> Any:
    """在游戏窗口发送组合键或单键，如 'ctrl+v'、'esc'、'enter'。"""
    return _safe_call("mw_ui_hotkey", winops.hotkey, combo, hwnd=hwnd or None)


@mcp.tool(annotations=RW)
def mw_ui_type_text(text: str, press_enter: bool = False, hwnd: int = 0) -> Any:
    """向游戏窗口输入文本（剪贴板粘贴方式，支持中文），可选按回车。"""
    return _safe_call("mw_ui_type_text", winops.type_text, text, hwnd=hwnd or None, press_enter=press_enter)


@mcp.tool(annotations=RW)
def mw_ui_fill_file_dialog(file_path: str) -> Any:
    """在弹出的 Windows 系统文件对话框中自动填入文件路径并点击‘打开’（若游戏为管理员运行需同权限）。"""
    return _safe_call("mw_ui_fill_file_dialog", winops.fill_file_dialog, file_path)


@mcp.tool(annotations=RO)
def mw_ui_list_windows() -> Any:
    """列出当前可见桌面窗口，便于排查游戏窗口句柄。"""
    return _safe_call("mw_ui_list_windows", winops.list_windows)


# ============================================================================
# 7. 三维世界坐标、相机投影与轴向标定
# ============================================================================
@mcp.tool(annotations=RO)
def mw_world_to_screen(x: float | None = None, y: float | None = None, z: float | None = None, target: str = "") -> Any:
    """用游戏引擎 Camera 投影接口（WorldToUIPoint / WorldToViewportPoint）把三维世界坐标投影到屏幕/UI 坐标，或传 target 投影角色头顶。"""
    return _call_bridge("mw_world_to_screen", "world_to_screen", {"x": x, "y": y, "z": z, "target": target or None}, timeout=15)


@mcp.tool(annotations=RO)
def mw_world_coords(
    op: str = "convert", x: float = 0, y: float = 0, z: float = 0, space: str = "world",
    target: str = "host_player", forward: float = 0, right: float = 0, up: float = 0, yaw_deg: float | None = None,
) -> Any:
    """三维坐标精确换算：op=convert 做 world 浮点坐标与 block 整数格互转（格中心=+0.5）；op=relative 以角色为基准按前/右/上距离与朝向角算目标世界坐标与所在格。"""
    return _call_bridge("mw_world_coords", "world_coords", {
        "op": op, "x": x, "y": y, "z": z, "space": space, "target": target,
        "forward": forward, "right": right, "up": up, "yaw_deg": yaw_deg,
    }, timeout=15)


@mcp.tool(annotations=IDEM)
def mw_axis_marker(
    op: str = "place", x: float | None = None, y: float | None = None, z: float | None = None,
    length: int = 3, group_id: str = "", blockid: int = 605, target: str = "host_player",
) -> Any:
    """在三维场景中放置/清除坐标轴标定块（白=原点、红=+X、绿=+Y高度、蓝=+Z），用于直观核验模型尺寸、脚底对齐与挂点偏移。清除传 op='clear'。"""
    return _call_bridge("mw_axis_marker", "axis_marker", {
        "op": op, "x": x, "y": y, "z": z, "length": length, "group_id": group_id or None,
        "blockid": blockid, "target": target,
    }, timeout=20)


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


@mcp.tool(annotations=IDEM)
def mw_input_helper(op: str = "status", allow_uac: bool = True, uac_timeout: float = 90.0,
                    idle_timeout: int = 14400) -> Any:
    """管理提权输入小助手（仅监听 127.0.0.1、白名单鼠标键盘/剪贴板操作，绝不执行任意代码）。
    op=status 查询；op=start 启动（MCP 非管理员而游戏为管理员时会弹一次 Windows UAC，用户点「是」后本次会话复用）；op=stop 关闭小助手。
    """
    def _run():
        try:
            if op == "status":
                return {"ok": True, "python_is_admin": winops.python_is_admin(), "helper": input_helper.helper_status(),
                        "manual_bat": str(input_helper.manual_launcher_bat_path())}
            if op == "start":
                if winops.python_is_admin():
                    return {"ok": True, "mode": "local_admin", "message": "当前 MCP 进程已是管理员权限，可直接本地执行屏幕点击，无需小助手。", "helper": input_helper.helper_status()}
                st, meta = input_helper.ensure_helper(allow_uac=allow_uac, uac_timeout=uac_timeout, idle_timeout=idle_timeout)
                return {"ok": True, "mode": "helper", "helper": st, "meta": meta}
            if op == "stop":
                return {"ok": True, **input_helper.stop_helper()}
            return {"ok": False, "success": False, "error": _err("INVALID_PARAMS", "op 必须是 status / start / stop")}
        except input_helper.HelperError as e:
            return {
                "ok": False, "success": False, "error": _err(e.code, str(e)),
                "manual_bat": str(input_helper.manual_launcher_bat_path()),
                "manual_steps": "在资源管理器中右键此 .bat 文件 -> 以管理员身份运行（保持黑窗口开着），再调用 mw_input_helper(op='status') 确认 running=true。",
            }
    return _safe_call("mw_input_helper", _run)


@mcp.tool(annotations=RO)
def mw_editor_live_view() -> Any:
    """返回游戏内嵌 Lua 脚本编辑器实时背景帧（WebViewBG.png）。即使主游戏窗口最小化，也能看到脚本编辑器画面与新旧程度。"""
    started = time.monotonic()
    png, meta = script_bootstrap.editor_live_background()
    images = [_img_content(png)] if png else None
    meta["hint"] = "图片像素空间是编辑器面板自身尺寸（通常 1120x765），不能直接当作客户区坐标点击；需要点击时先恢复主窗口并用 mw_ui_screenshot。"
    return _respond("mw_editor_live_view", meta, images=images, started=started)


@mcp.tool(annotations=RW)
def mw_script_recipe(action: str = "get", section: str = "inject_steps", index: int = -1,
                     step: dict[str, Any] | None = None, steps: list[dict[str, Any]] | None = None,
                     client_w: int = 0, client_h: int = 0) -> Any:
    """查看或标定「Lua 脚本自动注入」的屏幕点击配方。
    section: pre_inject_steps / inject_steps / save_steps / run_steps / open_editor_steps。
    action: get / set_steps / append_step / set_step / reset。
    step 支持 op=click(x,y,coord_mode='ratio'或'client_px') / hotkey(combo) / key(key) / paste_bridge / save_editor / sleep(ms)。
    若传 client_w/client_h，传 client_px 坐标的 step 会自动转成比例坐标，换分辨率也不易错位。
    """
    return _safe_call("mw_script_recipe", script_bootstrap.manage_recipe,
                      action=action, section=section, index=index, step=step, steps=steps, client_w=client_w, client_h=client_h)


@mcp.tool(annotations=RO)
def mw_official_mcp_status() -> Any:
    """查询游戏内置官方 MCP（默认 http://127.0.0.1:7800/mcp，uprefab-mcp，约 118 个工具）是否在线、已登录 uin、可用工具数。"""
    return _safe_call("mw_official_mcp_status", official_mcp.OfficialMCPClient().status)


@mcp.tool(annotations=RW)
def mw_official_mcp_call(tool_name: str, arguments: dict[str, Any] | None = None, confirm: bool = False) -> Any:
    """代理调用游戏内置官方 MCP 的任意工具（create_prefab / create_script_component / list_map_resources / set_property / place_blueprint 等）。
    delete_*/remove_* 等破坏性工具必须 confirm=True 才执行。注意该接口走纯 HTTP，无需 Lua 桥在线、无需管理员权限。
    """
    return _safe_call("mw_official_mcp_call", official_mcp.OfficialMCPClient().proxy_call,
                      tool_name, arguments or {}, confirm=confirm)


@mcp.tool(annotations=IDEM)
def mw_script_inject_official(attach_to_world: bool = True, run_in_editor: bool = True,
                              run_env: str = "run_and_edit", open_editor: bool = False) -> Any:
    """【无鼠标/免管理员】通过游戏内置官方 MCP 的 create_script_component 直接把 Lua 桥源码写入地图并挂载世界节点（同 uiid 原地更新，不重复创建）。
    注意：已启动的地图运行会话需重开/重新运行一次让新挂载组件启动；之后地图每次加载都会自动启动桥。
    """
    def _run():
        om = official_mcp.OfficialMCPClient()
        if not om.is_available():
            return {"ok": False, "success": False, "error": _err("OFFICIAL_MCP_OFFLINE", f"内置官方 MCP {om.url} 不可达（需新版客户端且已进入地图）。", retryable=True)}
        return om.inject_bridge_script(attach_to_world=attach_to_world, run_in_editor=run_in_editor, run_env=run_env, open_editor=open_editor)
    return _safe_call("mw_script_inject_official", _run)


@mcp.tool(annotations=IDEM)
def mw_script_auto_install(launch_game_if_missing: bool = True, allow_uac: bool = False, uac_timeout: float = 90.0,
                           game_launch_timeout: float = 150.0, bridge_wait_timeout: float = 45.0,
                           run_after_inject: bool = True, dry_run: bool = False,
                           use_official_mcp: bool = True, click_run_with_helper: bool = False) -> Any:
    """一键全自动引导 Lua 桥：① 桥已在线则直接幂等返回 → ② 默认优先用游戏内置官方 MCP 无头写入脚本代码并挂到世界节点（免鼠标/免管理员） → ③ 若无内置接口或显式 use_official_mcp=False，则用屏幕坐标配方点击编辑器粘贴/保存/运行 Lua 桥并轮询上线。
    屏幕坐标路径若遇游戏高权限且未开输入小助手，附手动启动输入小助手的 .bat 路径。
    """
    started = time.monotonic()
    try:
        res = script_bootstrap.auto_bootstrap_bridge(
            launch_game_if_missing=launch_game_if_missing, allow_uac=allow_uac, uac_timeout=uac_timeout,
            game_launch_timeout=game_launch_timeout, bridge_wait_timeout=bridge_wait_timeout,
            run_after_inject=run_after_inject, dry_run=dry_run,
            use_official_mcp=use_official_mcp, click_run_with_helper=click_run_with_helper,
        )
    except Exception as e:
        return _respond("mw_script_auto_install", {"ok": False, "success": False, "error": _err("EXEC_FAILED", f"{type(e).__name__}: {e}")}, started=started)
    images = []
    png = res.pop("_screenshot_png", None) or res.pop("screenshot_png_final", None)
    res.pop("screenshot_png_final", None)
    if png:
        images.append(_img_content(png))
    ok = bool(res.get("ok"))
    is_err = (not ok) and (res.get("error") or {}).get("code") in ("TIMEOUT",)
    res.setdefault("success", ok)
    return _respond("mw_script_auto_install", res, is_error=is_err, images=images or None, started=started)


# ============================================================================
# 7.6 7800 高层 IO 编排（纯 JSON、无截屏、无 OCR）
# ============================================================================
@mcp.tool(annotations=RO)
def mw_7800_status() -> Any:
    """查询内置官方 MCP(7800) 的健康状态：是否可达、uin、预制体管理器登录态、已挂载 libs、可用工具数、自动推断的 owid。
    这是所有 mw_7800_* 工具的前置体检；返回 reachable=false 说明客户端未进地图或无 7800 服务。"""
    return _safe_call("mw_7800_status", official_bridge.status)


@mcp.tool(annotations=RO)
def mw_7800_resources(action: str = "list", name: str = "", name_contains: str = "",
                      asset_kind: str = "", uuid: str = "", include_file: bool = False,
                      limit: int = 30) -> Any:
    """用 7800 结构化查询地图/资源库资源（替代 Lua 探测）。
    action=list: 列出资源（可按 name / name_contains / asset_kind 过滤，返回 id/name/assetType/分类）；
    action=get: 单个资源详情（uuid 必填，include_file=true 时带 fileData）；
    action=scripts: 只列 SCRIPT 脚本组件。"""
    return _safe_call("mw_7800_resources", official_bridge.resources,
                      action=action, name=name, name_contains=name_contains,
                      asset_kind=asset_kind, uuid=uuid, include_file=include_file, limit=limit)


@mcp.tool(annotations=RO)
def mw_7800_prefabs(action: str = "list", uuid: str = "", prefab_uuid: str = "", node_uuid: str = "",
                    component_name: str = "", owid: int | None = None) -> Any:
    """用 7800 读取预制体数据模型（自动 init_session 登录预制体管理器）。
    action=list: 列出地图默认库预制体；action=tree: get_prefab_tree(uuid) 完整序列化树；
    action=nodes: list_nodes(prefab_uuid)；action=node: get_node(prefab_uuid, node_uuid)；
    action=components: list_node_components(prefab_uuid, node_uuid)；
    action=schema: get_component_schema_for_node(prefab_uuid, node_uuid, component_name)。"""
    return _safe_call("mw_7800_prefabs", official_bridge.prefabs, action=action, uuid=uuid,
                      prefab_uuid=prefab_uuid, node_uuid=node_uuid, component_name=component_name, owid=owid)


@mcp.tool(annotations=RW)
def mw_7800_node(action: str, prefab_uuid: str = "", node_uuid: str = "", node_type: str = "",
                 name: str = "", parent_uuid: str = "", active: bool | None = None,
                 confirm: bool = False, owid: int | None = None) -> Any:
    """用 7800 编辑预制体节点：action=add（node_type/name/parent_uuid 可选）、action=set_props（改 name/active）、
    action=remove（删除节点子树，必须 confirm=true）。"""
    return _safe_call("mw_7800_node", official_bridge.node_edit, action=action, prefab_uuid=prefab_uuid,
                      node_uuid=node_uuid, node_type=node_type, name=name, parent_uuid=parent_uuid,
                      active=active, confirm=confirm, owid=owid)


@mcp.tool(annotations=RW)
def mw_7800_component(action: str, prefab_uuid: str = "", node_uuid: str = "",
                      component_name: str = "", confirm: bool = False, owid: int | None = None) -> Any:
    """用 7800 编辑节点组件：action=add 添加组件；action=remove 移除组件（必须 confirm=true）。"""
    return _safe_call("mw_7800_component", official_bridge.component_edit, action=action,
                      prefab_uuid=prefab_uuid, node_uuid=node_uuid, component_name=component_name,
                      confirm=confirm, owid=owid)


@mcp.tool(annotations=RW)
def mw_7800_property_set(prefab_uuid: str, node_uuid: str, component_name: str,
                         property_name: str, value: Any, owid: int | None = None) -> Any:
    """用 7800 设置组件属性（set_property）。值的格式取决于 SceneData 类型：可用 list_scene_data_types / mw_7800_prefabs(action=schema) 了解。"""
    return _safe_call("mw_7800_property_set", official_bridge.property_set, prefab_uuid=prefab_uuid,
                      node_uuid=node_uuid, component_name=component_name, property_name=property_name,
                      value=value, owid=owid)


@mcp.tool(annotations=RW)
def mw_7800_ui(action: str, uiid: str = "", node_id: str = "", ui_type: str = "", name: str = "",
               parent_id: str = "", attrs: dict[str, Any] | None = None, props: dict[str, Any] | None = None,
               prop: str = "", value: Any = None, confirm: bool = False, keep_open: bool = False) -> Any:
    """用 7800 操作 UI 工程：action=tree/node/add/set_props/set_prop/remove(需 confirm)/save/create。"""
    return _safe_call("mw_7800_ui", official_bridge.ui, action=action, uiid=uiid, node_id=node_id,
                      ui_type=ui_type, name=name, parent_id=parent_id, attrs=attrs, props=props,
                      prop=prop, value=value, confirm=confirm, keep_open=keep_open)


@mcp.tool(annotations=RW)
def mw_7800_blueprints(action: str = "list", key: str = "", name: str = "", name_contains: str = "",
                       x: int | None = None, y: int | None = None, z: int | None = None,
                       rotate: int | None = None, replace_all: bool = False,
                       params: dict[str, Any] | None = None) -> Any:
    """用 7800 查询/摆放蓝图：action=list 按 key/name/name_contains 过滤；
    action=place 在 x/y/z 坐标摆放（可传 rotate、replace_all 或 params 透传 place_blueprint 参数）。"""
    return _safe_call("mw_7800_blueprints", official_bridge.blueprint, action=action, key=key, name=name,
                      name_contains=name_contains, x=x, y=y, z=z, rotate=rotate,
                      replace_all=replace_all, params=params)


@mcp.tool(annotations=IDEM)
def mw_7800_script_set(code: str, name: str = official_bridge.RUNNER_NAME, uiid: str = "",
                       attach_to_world: bool = True, run_in_editor: bool = True,
                       run_env: str = "run_and_edit", open_editor: bool = False,
                       display_name: str = "", component_scope: str = "world") -> Any:
    """用 7800 的 create_script_component 写入/原地更新脚本组件（同 uiid 复用即原地更新并触发重启，缺省按 name 查找同名脚本复用）。
    先做本地 Lua 语法校验；返回 7800 的确认结构（runtime_started / world_saved 等），不含运行结果。"""
    return _safe_call("mw_7800_script_set", official_bridge.script_upsert, code=code, name=name, uiid=uiid,
                      attach_to_world=attach_to_world, run_in_editor=run_in_editor,
                      run_env=run_env, open_editor=open_editor, display_name=display_name,
                      component_scope=component_scope)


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
    原生桥就绪后 mw_lua_run / mw_native_lua 会直接返回 Lua 运行结果（JSON，结构化、毫秒级），不再只是提交确认。"""
    return _safe_call("mw_native_status", native_bridge.status)


@mcp.tool(annotations=RW)
def mw_native_inject(pid: int | None = None, trigger_state: bool = True) -> Any:
    """手动强制注入随包 mw_bridge.dll 并等待端口就绪（通常不需要：助手在线时桥会被自动注入，
    包括游戏重启后）。仅用于立即重注入/指定进程/自动注入被 MW_AUTO_INJECT=0 关闭时。
    前置条件：运行过 tools/start_native_bridge_admin.bat（一次 UAC）启动提权注入助手（mw_native_status 可见 helper.running=true）。
    注入后 Lua 状态由桥自身的 IAT hooks 自动捕获（游戏每帧调用 lua_pcall），无需 7800；
    仅在等待超时后（trigger_state=true）才尝试用 7800 触发一次脚本执行作为兜底。
    返回 {ok, injected_now, lua_state, pid, port, health}；DLL 只监听 127.0.0.1 且需要随机 Token。"""
    return _safe_call("mw_native_inject", native_bridge.ensure_injected, pid=pid, trigger_state=trigger_state)


@mcp.tool(annotations=RO)
def mw_native_modules() -> Any:
    """列出游戏进程当前已加载的模块（名称/基址/大小），用于确认 lua51.dll 与脚本相关模块。"""
    return _safe_call("mw_native_modules", native_bridge.modules)


@mcp.tool(annotations=RO)
def mw_native_capabilities() -> Any:
    """原生桥自描述：版本、协议、已启用特性（sessions / batch / api_reflect / logs / lua_timeout）、端点清单与限制。
    用于确认当前注入的 DLL 是否支持日志、会话、批处理与超时保护。"""
    return _safe_call("mw_native_capabilities", native_bridge.capabilities)


@mcp.tool(annotations=LUA_EXEC)
def mw_native_lua(code: str, timeout_ms: int = 5000, session: str = "", confirm: bool = False) -> Any:
    """【原生桥 Lua · 完整结果回读】直接注入的游戏 LuaJIT 状态里执行一段 Lua，并同步返回结构化结果：
    返回 {ok, count, results:[...], via:"native_bridge", ...}；任意长度返回值（数字/字符串/布尔/表转 JSON，深度≤4、表项≤80）。
    在游戏 UI 线程执行（WndProc 消息调度），代码会自动包进 function()，支持 `return ...`（可多返回值）；
    timeout_ms 由指令计数 hook 强制执行，超时返回 stage="timeout" 而不会卡死游戏。
    可选 session：在该命名会话环境里执行（持久变量、__index=_G，存于 Lua registry，不写入 _G/存档）。
    高权限能力，需 confirm=true。若桥未注入会先尝试自动注入（助手在线时），仍失败才报错。"""
    if not confirm:
        return _respond("mw_native_lua", {
            "ok": False, "success": False,
            "error": _err("CONFIRM_REQUIRED", "mw_native_lua 可在游戏进程内执行任意 Lua 代码，请确认代码安全后传 confirm=true 调用", retryable=False),
        })
    _native_auto("mw_native_lua")
    return _safe_call("mw_native_lua", native_bridge.lua, code, timeout_ms=timeout_ms, session=(session or None))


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


@mcp.tool(annotations=RO)
def mw_native_logs(since: int = 0, limit: int = 50, level: str = "", event: str = "") -> Any:
    """【可查询日志】读取原生桥内存日志环（最多保留 2048 条，seq 递增，游标分页）。
    每条含 seq / ts(ms) / level(info|warn|error|debug) / event / msg / detail / elapsed_ms。
    事件类型：lua(每次 Lua 执行：结果条数或错误+代码摘要+耗时)、capture(lua_State 捕获)、net(端口)、
    bridge(启动)、api(反射调用)、note(智能体写入，见 mw_native_log_event)。
    用法：首次 since=0 拉最近 N 条，之后传上次响应的 next 作为 since 只取新增；level="warn"|"error" 只看异常；
    event="lua" 只看 Lua 执行。返回 {ok, next, oldest, count, truncated, logs:[...]}。"""
    return _safe_call("mw_native_logs", native_bridge.logs, since=since, limit=limit, level=level, event=event)


@mcp.tool(annotations=RW)
def mw_native_clear_logs() -> Any:
    """清空原生桥内存日志环（seq 重置为 0；磁盘日志 native_bridge.log 不受影响）。用于清理噪声后复现问题。"""
    return _safe_call("mw_native_clear_logs", native_bridge.clear_logs)


@mcp.tool(annotations=RW)
def mw_native_log_event(msg: str, level: str = "info", event: str = "note", detail: str = "") -> Any:
    """向原生桥日志环写入一条智能体自定义日志（event 默认 note），便于在游戏操作时间线上对齐标记（如“开始放置方块”）。"""
    return _safe_call("mw_native_log_event", native_bridge.log_event, msg=msg, level=level, event=event, detail=detail)


@mcp.tool(annotations=RO)
def mw_native_api(path: str = "_G", prefix: str = "", depth: int = 1, limit: int = 200) -> Any:
    """【Lua API 反射】枚举游戏 Lua 全局或指定表路径的成员（名称+类型，按字母排序，最多 limit 条）。
    path 用点分标识符：_G / World / Player / Actor / GameObject / Block / Item / Mod 等；
    prefix 按完整路径前缀过滤（如 "World.Add"）；depth=1 同时展开子表成员（最多 3 层，自动防循环）。
    不依赖 7800 即可发现可调用的游戏接口，再配合 mw_native_lua / mw_native_batch 批量试探。"""
    _native_auto("mw_native_api")
    return _safe_call("mw_native_api", native_bridge.api, path=path, prefix=prefix, depth=depth, limit=limit)


# ============================================================================
# 7.7b 原生桥状态流（探针 / 长轮询事件流 / 条件等待）与无 UI 打开本地地图
# ============================================================================
@mcp.tool(annotations=RO)
def mw_native_stream(since: int = 0, wait_ms: int = 0, limit: int = 100, types: str = "", level: str = "") -> Any:
    """【状态流 · 长轮询】读取原生桥事件流（seq 游标，与 mw_native_logs 同源，但支持阻塞等待新事件，不必轮询）。
    事件类型 event：lua / capture / net / bridge / api / note / watch / wait / state；
    其中 state 事件由状态探针在状态变化时产生，data 字段就是变化后的状态快照 JSON（如
    {"lobby":false,"edit":true,"cur_world":31024076992189,"world":"table",...}），change 前的值请查上一条。
    参数：since=上次返回的 next（首次 0）；wait_ms>0 时最多阻塞 wait_ms（≤30000）直到出现匹配事件；
    types 逗号分隔过滤事件类型（如 "state,note"）；level=warn|error 只看异常。
    返回 {ok, next, oldest, count, truncated, more, waited_ms, events:[{seq,ts,level,event,msg,detail?,data?}]}。
    典型用法：先 mw_native_stream(since=0, limit=1) 取基线游标，再 mw_native_stream(since=next, wait_ms=20000, types="state")
    等待下一次状态变化（例如确认地图加载完成、角色进入世界、自定义探针条件翻转）。"""
    _native_auto("mw_native_stream")
    return _safe_call("mw_native_stream", native_bridge.stream, since=since, wait_ms=wait_ms, limit=limit,
                      types=types, level=level)


@mcp.tool(annotations=RW)
def mw_native_watch(action: str = "list", name: str = "", code: str = "", interval_ms: int = 500,
                    timeout_ms: int = 300, confirm: bool = False) -> Any:
    """【状态探针 · 可订阅的游戏状态】管理原生桥后台探针：每个探针每 interval_ms 在游戏 UI 线程执行一次 Lua，
    把首返回值（表/数字/字符串等）与上次快照比较，变化时自动发出 state 事件（data=新快照），
    供 mw_native_stream 长轮询或 mw_native_logs(event="state") 查询。
    action=list: 列出所有探针及当前快照 data / samples / changes / last_seq（内置 game 探针采样
      lobby / edit / editing / running / cur_world / world / player / loading）；
    action=add: 注册或替换探针（需 confirm=true；name 匹配 [A-Za-z0-9_-]{1,24}，最多 32 个；
      interval_ms 50..60000，timeout_ms 50..5000）。code 示例：return {x=..., y=..., z=...} 或
      return GameState 之类的自定义状态表；
    action=remove: 删除指定 name 探针；action=clear: 删除全部探针（含内置 game）。"""
    act = str(action or "list").lower()
    if act == "list":
        _native_auto("mw_native_watch")
        return _safe_call("mw_native_watch", native_bridge.watch_list)
    if act == "add":
        if not confirm:
            return _respond("mw_native_watch", {"ok": False, "success": False,
                                                "error": _err("CONFIRM_REQUIRED", "注册探针会周期性执行 Lua 代码，请确认代码安全后传 confirm=true", retryable=False)})
        if not str(name).strip() or not str(code).strip():
            return _respond("mw_native_watch", {"ok": False, "success": False,
                                                "error": _err("INVALID_PARAMS", "action=add 需要 name 与 code")})
        _native_auto("mw_native_watch")
        return _safe_call("mw_native_watch", native_bridge.watch_add, name=name, code=code,
                          interval_ms=interval_ms, timeout_ms=timeout_ms)
    if act in ("remove", "unwatch"):
        if not str(name).strip():
            return _respond("mw_native_watch", {"ok": False, "success": False,
                                                "error": _err("INVALID_PARAMS", "action=remove 需要 name")})
        return _safe_call("mw_native_watch", native_bridge.watch_remove, name=name)
    if act == "clear":
        return _safe_call("mw_native_watch", native_bridge.watch_remove, all_watches=True)
    return _respond("mw_native_watch", {"ok": False, "success": False,
                                        "error": _err("INVALID_PARAMS", "action 必须是 list / add / remove / clear")})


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
# 7.8 MCP 侧审计日志查询（本地 audit.jsonl）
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
