"""Standard MCP Server exposing MiniWorld automation tools (stdio / Streamable HTTP)."""
from __future__ import annotations

import json
from typing import Any

from mcp.server.fastmcp import FastMCP, Image

from .bridge import BridgeError, BridgeOfflineError, FileBridge
from .config import RUNTIME_DIR, get_config, get_lua_script, update_config
from .importer import load_profile, run_full_import, save_profile
from .model_tools import (
    candidate_model_strings,
    find_new_model_candidates,
    prepare_model_package,
    snapshot_model_files,
)
from . import winops

mcp = FastMCP(
    "MiniWorld MCP",
    instructions=(
        "迷你世界 UGC3.0 自动化与 3D 模型控制服务。底层通过游戏内 Lua 桥脚本调用官方 API。"
        "首次使用：调用 mw_bridge_get_script 把 Lua 桥脚本放进剪贴板，指导用户在地图【世界节点脚本】粘贴并运行一次；"
        "之后所有指令都通过 MCP 工具远程下发。做外部 3D 模型导入：先 mw_model_prepare_package 生成资源包，"
        "再 mw_model_import_auto 自动导入并解析 modelStr，最后 mw_model_set / mw_model_attach 挂载模型。"
    ),
)


def _bridge() -> FileBridge:
    return FileBridge()


def _call_bridge(action: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
    try:
        res = _bridge().call(action, params, timeout=timeout)
        return {"ok": True, "data": res}
    except BridgeOfflineError as e:
        return {"ok": False, "offline": True, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _safe(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ============================================================================
# 1. 桥接与生命周期
# ============================================================================
@mcp.tool()
def mw_bridge_status() -> dict[str, Any]:
    """检查 Lua 桥是否在线（通过游戏内周期任务刷新的 beacon 文件判断），并报告本 MCP 进程是否有管理员权限（影响 UI 模拟点击）。"""
    res = _safe(_bridge().status)
    if isinstance(res, dict):
        res["python_is_admin"] = winops.python_is_admin()
    return res


@mcp.tool()
def mw_bridge_get_script(auto_copy: bool = True, include_code: bool = False) -> dict[str, Any]:
    """生成已配置好桥目录与令牌的 Lua 桥脚本，并默认复制到剪贴板。

    一次性引导：用户在 UGC3.0 地图【创作工具 3.0 -> 世界节点脚本】新建脚本，清空默认代码，
    粘贴本脚本并保存、进入游玩状态。之后地图开着即可被 MCP 远程调用。
    """
    script = get_lua_script()
    out_path = RUNTIME_DIR / "mw_bridge_rendered.lua"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(script, encoding="utf-8")
    copied = False
    err = None
    if auto_copy:
        try:
            winops.set_clipboard_text(script)
            copied = True
        except Exception as e:
            err = str(e)
    res = {
        "ok": True,
        "script_path": str(out_path),
        "bridge_dir": str(_bridge().bridge_dir).replace("\\", "/"),
        "clipboard_copied": copied,
        "clipboard_error": err,
        "lines": script.count("\n") + 1,
        "bootstrap_steps": [
            "1. 打开一张【创作工具 3.0（UGC3.0）】地图（冒险/极限或自制玩法，非旧版 1.0/2.0 工具地图）。",
            "2. 点击右上角脚本图标创建【世界节点脚本】，删除模板代码，Ctrl+V 粘贴剪贴板脚本。",
            "3. 保存并运行/进入地图（脚本会在世界启动时自动运行）。",
            "4. 看到聊天框提示 [MiniWorld MCP] 桥接已启动 后，调用 mw_ping 验证在线。",
        ],
    }
    if include_code:
        res["script_text"] = script
    return res


@mcp.tool()
def mw_ping() -> dict[str, Any]:
    """测试游戏内 Lua 桥连通性，返回 Lua 端读写后端和主机玩家 UIN。"""
    return _call_bridge("ping", {}, timeout=10)


@mcp.tool()
def mw_lua_exec(code: str, timeout: float = 30.0) -> dict[str, Any]:
    """在游戏 Lua 沙盒中执行任意 Lua 代码（return 的值会作为 results 返回）。用于调用全部官方 API。"""
    return _call_bridge("lua", {"code": code}, timeout=timeout)


@mcp.tool()
def mw_probe_environment() -> dict[str, Any]:
    """探测游戏 Lua 环境：可用文件 IO 后端、getStdioRoot 路径、全局函数/模块绑定情况。"""
    return _call_bridge("probe", {}, timeout=15)


@mcp.tool()
def mw_probe_lua_import_bindings() -> dict[str, Any]:
    """探测当前客户端 Lua 沙盒是否暴露了内部模型导入函数（如 importResModelZip 等）。"""
    return _call_bridge("probe_import_bindings", {}, timeout=15)


# ============================================================================
# 2. 玩家、世界、方块、预制体
# ============================================================================
@mcp.tool()
def mw_player_get_pos(target: str = "host_player") -> dict[str, Any]:
    """获取玩家/对象坐标。target 默认本机主机玩家，也可传对象 ID 数字字符串。"""
    return _call_bridge("player_pos", {"target": target})


@mcp.tool()
def mw_player_teleport(x: float, y: float, z: float, target: str = "host_player") -> dict[str, Any]:
    """传送玩家/对象到指定三维坐标。"""
    return _call_bridge("teleport", {"x": x, "y": y, "z": z, "target": target})


@mcp.tool()
def mw_spawn_prefab(
    prefab_id: str | int | None = None,
    object_type: int | str | None = "Mob",
    x: float = 0, y: float = 0, z: float = 0,
    num: int = 1,
    asset_id: str | None = None,
    world_id: int | None = None,
    trigger: bool = False,
) -> dict[str, Any]:
    """生成预制体/生物对象并返回 objids。字符串预制 ID 用 CreatePrefabInst；asset_id(r2_...) 自动经 Mod:GetCfgIdByAssetId 转换。"""
    return _call_bridge("spawn_prefab", {
        "prefab_id": prefab_id, "object_type": object_type, "x": x, "y": y, "z": z,
        "num": num, "asset_id": asset_id, "world_id": world_id, "trigger": trigger,
    }, timeout=40)


@mcp.tool()
def mw_block_place_blocks(
    blocks: list[dict[str, Any]] | None = None,
    box: dict[str, int] | None = None,
    blockid: int | str = 605,
    color: int | None = None,
    face: int = 0,
    batch_per_tick: int = 150,
) -> dict[str, Any]:
    """非阻塞分帧批量放置方块（默认 605 颜色方块，color 为 0xRRGGBB 整数，关闭全局触发事件防卡顿）。

    可传 blocks=[{"x":1,"y":2,"z":3,"color":16711680}, ...] 或 box={"x1":..,"y1":..,"z1":..,"x2":..,"y2":..,"z2":..}。
    立即返回 job_id，用 mw_job_status 查询进度。
    """
    return _call_bridge("place_blocks", {
        "blocks": blocks, "box": box, "blockid": blockid, "color": color,
        "face": face, "batch_per_tick": batch_per_tick,
    }, timeout=25)


@mcp.tool()
def mw_job_status(job_id: str) -> dict[str, Any]:
    """查询批量方块任务进度（total / done / failed / finished）。"""
    return _call_bridge("job_status", {"job_id": job_id})


@mcp.tool()
def mw_notify(msg: str) -> dict[str, Any]:
    """在游戏内发送系统聊天消息。"""
    return _call_bridge("notify", {"msg": msg})


# ============================================================================
# 3. 真实 3D 模型挂载、挂点拼装、动画、道具子部件
# ============================================================================
@mcp.tool()
def mw_model_set(
    model: str = "",
    candidates: list[str] | None = None,
    asset_id: str = "",
    target: str = "host_player",
    method: str = "auto",
    enable_custom: bool = True,
) -> dict[str, Any]:
    """给玩家或生物设置三维模型外观。

    model 支持官方资源串，如 UGCPackage_s_<资源ID>、mob_3101、itemprefab_<id> 等；
    不确定前缀时传 asset_id（如雪花数字 ID）自动生成 UGCObj_/UGCOmod_/UGCPackage_s_ 候选依次尝试。
    target 默认 "host_player"（本机玩家），也可传任意生物 objid。
    """
    cand_list = list(candidates or [])
    if model:
        cand_list.append(model)
    if asset_id:
        cand_list.extend(candidate_model_strings(asset_id))
    if not cand_list:
        return {"ok": False, "error": "请提供 model、candidates 或 asset_id 之一"}
    return _call_bridge("set_model", {
        "target": target, "candidates": cand_list, "method": method, "enable_custom": enable_custom,
    }, timeout=45)


@mcp.tool()
def mw_model_recover(target: str = "host_player") -> dict[str, Any]:
    """恢复角色初始外观模型。"""
    return _call_bridge("recover_model", {"target": target})


@mcp.tool()
def mw_model_attach(
    model: str,
    target: str = "host_player",
    bone_name: str = "",
    pos: dict[str, float] | None = None,
    scale: dict[str, float] | None = None,
    rotate: dict[str, float] | None = None,
    part_name: str = "",
    anchor_id: int | None = None,
    part_type: int = 0,
) -> dict[str, Any]:
    """给角色的骨骼/挂点添加模型子部件（翅膀、披风、肩甲、头盔、悬浮武器等）。

    传 bone_name（骨骼名，如头部/手部骨骼）走 AddAnchorMeshItemForTrigger（可带局部偏移/缩放/旋转）；
    传 anchor_id 走 AddAnchorMeshItemWithParam（官方枪械/Avatar 挂点编号）。
    """
    p: dict[str, Any] = {"model": model, "target": target, "part_type": part_type}
    if bone_name:
        p.update({"bone_name": bone_name, "pos": pos, "scale": scale, "rotate": rotate, "part_name": part_name or None})
    else:
        p.update({"anchor_id": anchor_id if anchor_id is not None else 0})
    return _call_bridge("attach_model", p, timeout=30)


@mcp.tool()
def mw_model_remove_part(
    target: str = "host_player", part_name: str = "", bone_name: str = "", index: int = 0
) -> dict[str, Any]:
    """移除指定挂点子部件（按 part_name / bone_name / 从1开始的 index 三选一）。"""
    return _call_bridge("remove_model_part", {
        "target": target, "part_name": part_name or None, "bone_name": bone_name or None, "index": index,
    })


@mcp.tool()
def mw_model_play_anim(anim: str, speed: float = 1.0, loop: bool = False, target: str = "host_player") -> dict[str, Any]:
    """播放模型动画（Model:PlayAni，失败回退 Actor:PlayAnim）。anim 为动画名或编号。"""
    return _call_bridge("play_anim", {"anim": anim, "speed": speed, "loop": loop, "target": target})


@mcp.tool()
def mw_item_add_part(
    inst_id: int,
    model: str,
    part_name: str = "part1",
    bone_name: str = "muzzle",
    offset: dict[str, float] | None = None,
    rot: dict[str, float] | None = None,
    scale: dict[str, float] | None = None,
) -> dict[str, Any]:
    """给道具实例动态添加模型子部件（Item:AddSubModelPart），例如给枪械挂枪口/给武器加装饰部件。模型同步约需0.5秒。"""
    return _call_bridge("item_add_part", {
        "inst_id": inst_id, "model": model, "part_name": part_name, "bone_name": bone_name,
        "offset": offset, "rot": rot, "scale": scale,
    })


@mcp.tool()
def mw_item_del_part(inst_id: int, part_name: str = "", index: int = 1) -> dict[str, Any]:
    """删除道具实例上的模型子部件。"""
    return _call_bridge("item_del_part", {"inst_id": inst_id, "part_name": part_name or None, "index": index})


# ============================================================================
# 4. 外部模型资源包制作与全自动导入
# ============================================================================
@mcp.tool()
def mw_model_prepare_package(
    input_path: str,
    package_format: str = "auto",
    target_height: float | None = 2.0,
    flip_z: bool = False,
) -> dict[str, Any]:
    """离线把外部 3D 模型转为迷你世界可导入的资源包（不需要游戏在线）。

    支持 .glb / .obj / .fbx：
      - .fbx（UGC3.0 PC 1.43+ 原生支持外部 FBX 导入）：直接返回 .fbx 文件路径。
      - .glb / .obj：转换并打包成 <base>.obj + <base>.png 扁平 zip（模型对象名、obj名、png名一致）。
      - target_height：自动缩放到目标高度（角色建议 2.0 单位，摆件可传 None 保持原尺寸）；脚底自动落在 y=0。
    """
    return _safe(prepare_model_package, input_path, package_format=package_format, target_height=target_height, flip_z=flip_z)


@mcp.tool()
def mw_model_import_auto(
    input_path: str = "",
    package_format: str = "auto",
    target_height: float | None = 2.0,
    flip_z: bool = False,
    mode: str = "auto",
    ui_steps: list[dict[str, Any]] | None = None,
    apply_after: bool = False,
    target: str = "host_player",
    model_str: str = "",
    asset_id: str = "",
) -> dict[str, Any]:
    """全自动外部模型导入编排工具（无需人类点击鼠标）。

    流程：模型格式转换打包 -> 探测 Lua 内部导入接口 -> UI 自动导入（使用已标定 profile 或 ui_steps）
         -> 原生文件对话框自动填路径 -> 复制资源 ID/扫描新文件 -> 可选 Lua 自动试挂载验证 modelStr。

    若首次使用且坐标 profile 未标定（calibrated=false），不会盲点坐标，而返回当前窗口截图和 need_ui_steps；
    AI 外壳只需看截图点击【资源库->模型->新建->导入外部资源】后调用 mw_ui_fill_file_dialog，
    或把点击序列通过 ui_steps 传给本工具（或保存为标定 profile），即可全程自动完成。
    也可直接传已有的 model_str / asset_id 跳过文件导入直接挂载。
    """
    return _safe(run_full_import, input_path, package_format=package_format, target_height=target_height,
                 flip_z=flip_z, mode=mode, ui_steps=ui_steps, apply_after=apply_after, target=target,
                 model_str=model_str or None, asset_id=asset_id or None)


@mcp.tool()
def mw_model_discover_candidates(since_ts: float = 0.0) -> dict[str, Any]:
    """扫描本地自定义模型目录，查找指定时间戳之后新导入/修改的资源文件并提取候选 modelStr 列表。"""
    snap = snapshot_model_files()
    before = {p: meta for p, meta in snap.items() if meta[0] < since_ts} if since_ts > 0 else {}
    return find_new_model_candidates(before)


@mcp.tool()
def mw_save_import_profile(
    before_file_dialog: list[dict[str, Any]],
    after_file_dialog: list[dict[str, Any]] | None = None,
    copy_id_steps: list[dict[str, Any]] | None = None,
    import_wait_sec: float = 5.0,
) -> dict[str, Any]:
    """保存标定后的 UI 自动导入点击坐标（归一化 0~1），之后 mw_model_import_auto 可直接一键无人值守导入。"""
    prof = load_profile()
    prof["calibrated"] = True
    prof["before_file_dialog"] = before_file_dialog
    if after_file_dialog is not None:
        prof["after_file_dialog"] = after_file_dialog
    if copy_id_steps is not None:
        prof["copy_id_steps"] = copy_id_steps
    prof["import_wait_sec"] = import_wait_sec
    path = save_profile(prof)
    return {"ok": True, "profile_path": str(path), "calibrated": True}


# ============================================================================
# 5. 窗口视觉与 UI 驱动（AI 外壳可直接“看见”游戏并操控界面）
# ============================================================================
@mcp.tool()
def mw_ui_screenshot(hwnd: int = 0):
    """截取迷你世界游戏窗口画面，返回 PNG 图片（供视觉模型直接查看）及保存路径。"""
    png_bytes, path, rect = winops.screenshot_game(hwnd=hwnd or None)
    meta = json.dumps({"screenshot_path": str(path) if path else None, "window_rect": rect}, ensure_ascii=False)
    return [Image(data=png_bytes, format="png"), meta]


@mcp.tool()
def mw_ui_click(
    x: float, y: float, normalized: bool = True, button: str = "left", clicks: int = 1, hwnd: int = 0
) -> dict[str, Any]:
    """点击游戏窗口内坐标。normalized=True 时 x/y 为窗口宽高比例（0~1），否则为像素偏移。"""
    return _safe(winops.click_at, hwnd=hwnd or None, x=x, y=y, normalized=normalized, button=button, clicks=clicks)


@mcp.tool()
def mw_ui_hotkey(combo: str, hwnd: int = 0) -> dict[str, Any]:
    """在游戏窗口发送组合键或单键，如 'ctrl+v'、'esc'、'enter'。"""
    return _safe(winops.hotkey, combo, hwnd=hwnd or None)


@mcp.tool()
def mw_ui_type_text(text: str, press_enter: bool = False, hwnd: int = 0) -> dict[str, Any]:
    """向游戏窗口输入文本（剪贴板粘贴方式，支持中文），可选按回车。"""
    return _safe(winops.type_text, text, hwnd=hwnd or None, press_enter=press_enter)


@mcp.tool()
def mw_ui_fill_file_dialog(file_path: str) -> dict[str, Any]:
    """自动在弹出的 Windows 系统文件打开对话框中填入指定文件路径并点击‘打开’（支持 .zip / .fbx 等）。"""
    return _safe(winops.fill_file_dialog, file_path)


@mcp.tool()
def mw_ui_list_windows() -> list[dict[str, Any]]:
    """列出当前可见桌面窗口，便于排查游戏窗口句柄。"""
    return winops.list_windows()


# ============================================================================
# 6. 配置
# ============================================================================
@mcp.tool()
def mw_get_config() -> dict[str, Any]:
    """查看 MCP 当前配置（桥目录、游戏数据目录、超时时间、窗口标题等）。"""
    return get_config()


@mcp.tool()
def mw_update_config(updates: dict[str, Any]) -> dict[str, Any]:
    """更新 MCP 运行配置（例如 bridge_dir、game_data_dir、poll_interval、command_timeout）。"""
    return update_config(updates)


def main(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765) -> None:
    if transport in ("streamable-http", "sse"):
        mcp.settings.host = host
        mcp.settings.port = port
    mcp.run(transport=transport)  # type: ignore[arg-type]
