"""Full-auto external model import pipeline (Lua internal import + UI automation + ID capture)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .bridge import BridgeError, FileBridge
from .config import PROFILE_PATH, RUNTIME_DIR, RUNTIME_PROFILE_PATH, get_config
from .model_tools import (
    candidate_model_strings,
    find_new_model_candidates,
    prepare_model_package,
    snapshot_model_files,
)
from . import winops


def load_profile() -> dict[str, Any]:
    cfg = get_config()
    p = Path(cfg.get("profile_path") or PROFILE_PATH)
    if RUNTIME_PROFILE_PATH.exists():
        p = RUNTIME_PROFILE_PATH
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))


def save_profile(profile: dict[str, Any]) -> Path:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_PROFILE_PATH.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return RUNTIME_PROFILE_PATH


def _run_steps(steps: list[dict[str, Any]], hwnd: int) -> list[dict[str, Any]]:
    log = []
    for step in steps:
        try:
            if step.get("action", "click") == "key":
                winops.press_key(step.get("key", "ENTER"))
                r = {"key": step.get("key")}
            elif step.get("action") == "hotkey":
                winops.hotkey(step.get("combo", "ctrl+v"))
                r = {"hotkey": step.get("combo")}
            else:
                r = winops.click_at(
                    hwnd=hwnd,
                    x=float(step.get("x", 0.5)),
                    y=float(step.get("y", 0.5)),
                    normalized=True,
                    button=step.get("button", "left"),
                    clicks=int(step.get("clicks", 1)),
                )
            log.append({"name": step.get("name"), "ok": True, **r})
        except Exception as e:
            log.append({"name": step.get("name"), "ok": False, "error": str(e)})
            if not step.get("optional", False):
                raise
        time.sleep(float(step.get("wait_sec", 0.8)))
    return log


def _looks_like_asset_or_model_str(s: str) -> bool:
    s = s.strip()
    if not s or len(s) > 200 or "\n" in s:
        return False
    return s.startswith(("r2_", "UGCObj_", "UGCOmod_", "UGCPackage_", "r1_", "r0_")) or s.isdigit()


def _capture_id_from_clipboard(steps: list[dict[str, Any]], hwnd: int) -> str | None:
    before = winops.get_clipboard_text()
    winops.set_clipboard_text("")
    try:
        _run_steps(steps, hwnd)
        val = winops.get_clipboard_text().strip()
        if val and val != before.strip() and _looks_like_asset_or_model_str(val):
            return val
    except Exception:
        pass
    return None


def _try_lua_internal_import(bridge: FileBridge, package_path: str) -> dict[str, Any]:
    """Try runtime-exposed model import bindings inside Lua; return found/bound info."""
    try:
        probe = bridge.call("probe_import_bindings", {}, timeout=12)
        return {"attempted": True, "lua_bindings": probe, "used_lua_import": False}
    except BridgeError as e:
        return {"attempted": True, "error": str(e), "used_lua_import": False}


def _verify_candidates_in_game(bridge: FileBridge, candidates: list[str], target: str = "host_player",
                               apply_target: str | None = None) -> dict[str, Any] | None:
    """Try candidate model strings in Lua until one reports success."""
    if not candidates or not bridge.status()["online"]:
        return None
    try:
        if apply_target:
            return bridge.call("set_model", {"target": apply_target, "candidates": candidates, "method": "auto"}, timeout=40)
        # 不在宿主角色的外观上做试错，默认只返回候选；调用方指定 apply_after 时才挂载
        return None
    except Exception as e:
        return {"error": str(e)}


def run_full_import(
    input_path: str,
    package_format: str = "auto",
    target_height: float | None = 2.0,
    flip_z: bool = False,
    mode: str = "auto",
    ui_steps: list[dict[str, Any]] | None = None,
    apply_after: bool = False,
    target: str = "host_player",
    model_str: str | None = None,
    asset_id: str | None = None,
) -> dict[str, Any]:
    """Orchestrate model packaging + import + resource ID/modelStr resolution.

    mode:
      - "auto": Lua 内部绑定探测 + UI 导入（优先已标定 profile；未标定时返回 need_ui_steps 让 AI 看截图接管点击）
      - "lua":  仅尝试 Lua 内部导入绑定
      - "ui":   走 Windows UI 自动导入（profile 已标定或用 ui_steps）
    """
    result: dict[str, Any] = {"ok": False, "stages": {}}

    # 若用户已经给出资源 ID / 模型串，直接跳过导入并进入 Lua 挂载
    if model_str or asset_id:
        mstrs = [model_str] if model_str else []
        if asset_id:
            if asset_id.startswith("r2_"):
                mstrs.append(asset_id)  # Lua 可 Mod:GetCfgIdByAssetId，或拼 UGC 前缀
            mstrs.extend(candidate_model_strings(asset_id))
        result["stages"]["input_id"] = {"model_str": model_str, "asset_id": asset_id}
        if apply_after:
            br = FileBridge()
            res = br.call("set_model", {"target": target, "candidates": mstrs, "method": "auto"}, timeout=45)
            result["stages"]["apply"] = res
            result["ok"] = bool(res.get("success"))
            result["model_str_used"] = res.get("model_str")
        else:
            result["ok"] = True
            result["model_str_candidates"] = mstrs
        return result

    # 1. 打包 / 转换格式
    pkg = prepare_model_package(input_path, target_height=target_height, flip_z=flip_z, package_format=package_format)
    result["stages"]["package"] = pkg
    import_file = pkg["import_file"]

    br = FileBridge()

    # 2. Lua 内部导入绑定探测（只读探测是否存在内部接口）
    if mode in ("auto", "lua"):
        result["stages"]["lua_import_probe"] = _try_lua_internal_import(br, import_file)
        if mode == "lua":
            return result

    # 3. UI 自动导入
    profile = load_profile()
    hwnd = winops.find_game_window()
    result["window_hwnd"] = hwnd

    steps_before = ui_steps if ui_steps is not None else profile.get("before_file_dialog", [])
    use_profile_after = profile.get("after_file_dialog", [])
    use_copy_steps = profile.get("copy_id_steps", [])

    if ui_steps is None and not profile.get("calibrated", False):
        # 不盲点未知坐标：返回当前游戏窗口截图与操作指引，由 AI 外壳视觉点击或传入 ui_steps
        shot_bytes, shot_path, rect = winops.screenshot_game(hwnd)
        shot_out = str(shot_path)
        result.update({
            "ok": False,
            "status": "need_ui_steps",
            "import_file": import_file,
            "screenshot_path": shot_out,
            "window_rect": rect,
            "message": (
                "模型资源包已生成，但当前导入 UI 坐标尚未标定。为不点错按钮，未执行盲点击。"
                "全自动完成方式（无需人类操作）：AI 查看截图后用 mw_ui_click / mw_ui_hotkey 依次点击 "
                "【资源库】->【模型】->【新建】->【导入外部资源】；弹出文件框后调用 "
                "mw_ui_fill_file_dialog(file_path=import_file)；再点【确定导入】，最后调用 "
                "mw_model_discover_candidates(since_ts) 或传入 ui_steps 重新调用本工具完成闭环，"
                "并用 mw_save_import_profile 保存标定坐标供下次一键执行。"
            ),
        })
        return result

    before_snap = snapshot_model_files()
    since_ts = time.time()
    clipboard_before = winops.get_clipboard_text()

    # 窗口前置与导入前点击
    winops.focus_window(hwnd)
    stage_log = _run_steps(steps_before, hwnd)
    result["stages"]["ui_before"] = stage_log

    # 原生文件对话框自动填写并确认
    result["stages"]["file_dialog"] = winops.fill_file_dialog(import_file, timeout=25.0)
    time.sleep(1.5)

    if use_profile_after:
        result["stages"]["ui_after"] = _run_steps(use_profile_after, hwnd)

    wait_s = float(profile.get("import_wait_sec", 5.0))
    time.sleep(wait_s)
    result["stages"]["post_import_candidates"] = find_new_model_candidates(before_snap)

    model_strs: list[str] = []
    asset_ids: list[str] = []

    # 优先：右键复制资源 ID
    if use_copy_steps:
        copied = _capture_id_from_clipboard(use_copy_steps, hwnd)
        if copied:
            result["stages"]["clipboard_id"] = copied
            if copied.startswith("r2_"):
                asset_ids.append(copied)
                mstrs.extend(candidate_model_strings(copied))
            elif copied.startswith(("UGCObj_", "UGCOmod_", "UGCPackage_", "mob_", "item_")):
                model_strs.insert(0, copied)
            else:
                model_strs.extend(candidate_model_strings(copied))

    # 次选：磁盘扫描到的候选 ID 生成 modelStr
    pc = result["stages"]["post_import_candidates"]
    for m in pc.get("model_str_candidates", []):
        if m.startswith("r2_"):
            asset_ids.append(m)
        else:
            model_strs.append(m)

    # 去重
    model_strs = list(dict.fromkeys(model_strs))
    asset_ids = list(dict.fromkeys(asset_ids))
    result["model_str_candidates"] = model_strs
    result["asset_id_candidates"] = asset_ids
    result["ok"] = True
    result["status"] = "import_triggered"
    result["import_since_ts"] = since_ts

    # 可选：直接在 Lua 中挂载候选模型验证哪个真实可用（全自动闭环的最后一步）
    if apply_after:
        target_list = model_strs[:8]
        if asset_ids:
            target_list = target_list + [f"__ASSET__{a}" for a in asset_ids[:3]]
        try:
            if model_strs:
                result["stages"]["apply"] = br.call(
                    "set_model", {"target": target, "candidates": model_strs[:10], "method": "auto"}, timeout=60
                )
                if result["stages"]["apply"].get("success"):
                    result["model_str_used"] = result["stages"]["apply"].get("model_str")
        except Exception as e:
            result["stages"]["apply_error"] = str(e)

    if clipboard_before and clipboard_before != winops.get_clipboard_text():
        # 不强行还原用户剪贴板，避免干扰复制结果，仅记录
        result["clipboard_note"] = "剪贴板已更新为导入相关文本"
    return result
