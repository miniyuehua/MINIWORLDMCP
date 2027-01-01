"""Full-auto external model import pipeline (Lua internal import + FGUI semantic UI + precise Win32 fallback + ID capture)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import asset_registry, fgui_client, import_events, winops
from .native_ops import NativeBridgeAdapter
from .config import PROFILE_PATH, RUNTIME_DIR, RUNTIME_PROFILE_PATH, get_config
from .model_tools import (
    candidate_model_strings,
    find_new_model_candidates,
    prepare_model_package,
    snapshot_model_files,
)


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


def _run_steps(steps: list[dict[str, Any]], hwnd: int, bridge: Any | None = None, allow_win32_fallback: bool = False) -> list[dict[str, Any]]:
    if bridge is not None:
        # run_semantic_steps 内部对纯 click 步骤走 DPI 感知 client_px 坐标，对 fgui_click 走引擎内点击
        if not allow_win32_fallback:
            steps = [{k: v for k, v in s.items() if k != "fallback"} for s in steps]
        return fgui_client.run_semantic_steps(bridge, steps, hwnd=hwnd)
    out = []
    for step in steps:
        try:
            r = fgui_client._run_win32_step(step, hwnd)
            out.append({"name": step.get("name"), "ok": True, **r})
        except Exception as e:
            out.append({"name": step.get("name"), "ok": False, "error": str(e)})
            if not step.get("optional", False):
                raise
        time.sleep(float(step.get("wait_sec", 0.8)))
    return out


_IMPORTED_MODELS_LUA = r"""
local f=rawget(_G,"LoadResourceLibModel_UGC")
if type(f)~="function" then return "__NO_API__" end
local ok,ret=pcall(f,nil,nil,nil)
if not ok or type(ret)~="table" then return "__ERR__" end
local out={}
for _,v in pairs(ret) do
  if type(v)=="table" then
    out[#out+1]={id=tostring(v.id or ""), resId=tostring(v.resId or ""), modelname=tostring(v.modelname or ""),
      modelfilename=tostring(v.modelfilename or ""), resType=tonumber(v.resType or 0),
      modeltype=tonumber(v.modeltype or 0), resourceStatus=tonumber(v.resourceStatus or 0)}
  end
end
return out
"""


def list_imported_models(timeout_ms: int = 4000) -> list[dict[str, Any]]:
    """列出资源库里已导入的自定义模型（真机实测：id=importmodel_s_<resId>，resId=s_<snowflake>）。

    数据来源：游戏 Lua 全局 ``LoadResourceLibModel_UGC(nil,nil,nil)`` 返回当前可见的 UGC 模型条目；
    这是「导入设置 -> 确定」后资源 ID 的唯一稳定读取点（落盘文件均为哈希名，不含 ID）。
    """
    try:
        from . import native_bridge
        res = native_bridge.lua(_IMPORTED_MODELS_LUA, timeout_ms=timeout_ms)
        if not isinstance(res, dict) or not res.get("ok"):
            return []
        vals = res.get("results") or []
        if not vals or not isinstance(vals[0], list):
            return []
        return [e for e in vals[0] if isinstance(e, dict) and e.get("id")]
    except Exception:
        return []


def _looks_like_asset_or_model_str(s: str) -> bool:
    s = s.strip()
    if not s or len(s) > 200 or "\n" in s:
        return False
    return s.startswith(("r2_", "UGCObj_", "UGCOmod_", "UGCPackage_", "r1_", "r0_")) or s.isdigit()


def _capture_id_from_clipboard(steps: list[dict[str, Any]], hwnd: int, bridge: Any | None = None) -> str | None:
    before = winops.get_clipboard_text()
    winops.set_clipboard_text("")
    try:
        _run_steps(steps, hwnd, bridge=bridge, allow_win32_fallback=True)
        val = winops.get_clipboard_text().strip()
        if val and val != before.strip() and _looks_like_asset_or_model_str(val):
            return val
    except Exception:
        pass
    return None


def _try_lua_internal_import(bridge: Any, package_path: str) -> dict[str, Any]:
    try:
        probe = bridge.call("probe_import_bindings", {}, timeout=12)
        return {"attempted": True, "lua_bindings": probe, "used_lua_import": False}
    except Exception as e:
        return {"attempted": True, "error": str(e), "used_lua_import": False}


def _verify_candidates_in_game(bridge: Any, candidates: list[str], target: str = "host_player",
                               apply_target: str | None = None) -> dict[str, Any] | None:
    if not candidates or not bridge.status()["online"]:
        return None
    try:
        if apply_target:
            return bridge.call("set_model", {"target": apply_target, "candidates": candidates, "method": "auto"}, timeout=40)
        return None
    except Exception as e:
        return {"error": str(e)}


def _fgui_online(bridge: Any) -> bool:
    try:
        pr = bridge.call("ui_probe", {}, timeout=8)
        return bool(isinstance(pr, dict) and pr.get("success") and (pr.get("caps") or {}).get("fgui_roots", 0) > 0)
    except Exception:
        return False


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

    导入 UI 驱动优先级：
      1. FGUI 引擎内语义点击（按按钮文字定位，simulateClick 内部触发，绕过 Windows UIPI 管理员权限限制，且不会盲点坐标）
      2. DPI 感知（Per-Monitor V2）Win32 客户区物理像素点击（仅 profile 已标定或显式传入坐标步骤时兜底）
      3. 原生文件对话框 WM_SETTEXT + BM_CLICK 自动填路径
    """
    started = time.monotonic()
    result: dict[str, Any] = {"ok": False, "stages": {}}

    # 内容哈希快路径：同一源文件 + 打包变体已导入，跳过打包 / FGUI / 文件框 / 固定等待 / 全盘扫描
    if input_path and not (model_str or asset_id):
        try:
            hit = asset_registry.lookup(input_path, package_format, target_height, flip_z)
        except Exception:
            hit = None
        if hit and (hit.get("model_str") or hit.get("asset_id")):
            res = run_full_import(
                input_path="", package_format=package_format, target_height=target_height,
                flip_z=flip_z, mode=mode, ui_steps=ui_steps, apply_after=apply_after,
                target=target, model_str=hit.get("model_str", ""), asset_id=hit.get("asset_id", ""),
            )
            res["registry_hit"] = True
            res["registry_key"] = hit["key"]
            res["registry_confidence"] = hit.get("confidence")
            res["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            return res

    def _remember(r: dict[str, Any], import_file: str = "") -> dict[str, Any]:
        r["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
        if r.get("ok") and input_path:
            try:
                rec = asset_registry.record_import_result(
                    input_path, r, package_format=package_format,
                    target_height=target_height, flip_z=flip_z, import_file=import_file,
                )
                if rec:
                    r["registry_key"] = rec["key"]
            except Exception:
                pass
        return r

    if model_str or asset_id:
        mstrs = [model_str] if model_str else []
        if asset_id:
            if asset_id.startswith("r2_"):
                mstrs.append(asset_id)
            mstrs.extend(candidate_model_strings(asset_id))
        result["stages"]["input_id"] = {"model_str": model_str, "asset_id": asset_id}
        if apply_after:
            br = NativeBridgeAdapter()
            res = br.call("set_model", {"target": target, "candidates": mstrs, "method": "auto"}, timeout=45)
            result["stages"]["apply"] = res
            result["ok"] = bool(res.get("success"))
            result["model_str_used"] = res.get("model_str")
        else:
            result["ok"] = True
            result["model_str_candidates"] = mstrs
        return _remember(result)

    pkg = prepare_model_package(input_path, target_height=target_height, flip_z=flip_z, package_format=package_format)
    result["stages"]["package"] = pkg
    import_file = pkg["import_file"]

    br = NativeBridgeAdapter()
    fgui_ok = _fgui_online(br)
    result["fgui_available"] = fgui_ok

    if mode in ("auto", "lua"):
        result["stages"]["lua_import_probe"] = _try_lua_internal_import(br, import_file)
        if mode == "lua":
            return result

    profile = load_profile()
    try:
        hwnd = winops.find_game_window()
        result["window_hwnd"] = hwnd
    except Exception as e:
        hwnd = None
        result["window_find_error"] = str(e)

    steps_before = ui_steps if ui_steps is not None else profile.get("before_file_dialog", [])
    use_profile_after = profile.get("after_file_dialog", [])
    use_copy_steps = profile.get("copy_id_steps", [])

    # 若未标定：只有具备 FGUI 引擎内桥时才尝试“语义安全步骤”（找不到按钮文字绝不乱点），否则返回 need_ui_steps
    if ui_steps is None and not profile.get("calibrated", False):
        if fgui_ok and hwnd is not None:
            try:
                safe_steps = [s for s in steps_before if str(s.get("action", "")).startswith("fgui_") or s.get("text")]
                if safe_steps:
                    log = _run_steps(safe_steps, hwnd, bridge=br, allow_win32_fallback=False)
                    result["stages"]["ui_semantic_probe"] = log
                    if all(item.get("ok") for item in log):
                        steps_before = safe_steps
                        # 直接进入后续文件对话框流程（跳过重复前置点击）
                        return _remember(_finish_ui_import_steps(br, hwnd, import_file, result, steps_before, use_profile_after, use_copy_steps, profile, steps_already_run=True, apply_target=target, apply_after=apply_after), import_file)
            except Exception as e:
                result["stages"]["ui_semantic_probe_error"] = str(e)

        shot_bytes, shot_path, rect = winops.screenshot_game(hwnd)
        result.update({
            "ok": False, "status": "need_ui_steps", "import_file": import_file,
            "screenshot_path": str(shot_path), "window_rect": rect,
            "message": (
                "模型资源包已生成。当前 FGUI 语义定位未完整匹配（或 Lua 桥未开启 FGUI 能力），已停止盲点坐标。"
                "AI 全自动接管方式：调用 mw_fgui_find(text='资源库') / mw_fgui_act(op='click') 在引擎内点击【资源库】->【模型】->【新建】->【导入外部资源】"
                "（FGUI 内部点击不受游戏管理员 UIPI 权限影响），或参考窗口截图调用 mw_ui_click 点击，"
                "文件框弹出后调用 mw_ui_fill_file_dialog(file_path=import_file)。也可把点击序列作为 ui_steps 传给本工具。"
            ),
        })
        return result

    return _remember(_finish_ui_import_steps(br, hwnd, import_file, result, steps_before, use_profile_after, use_copy_steps, profile, steps_already_run=False, apply_target=target, apply_after=apply_after), import_file)


def _finish_ui_import_steps(
    br: Any, hwnd: int, import_file: str, result: dict[str, Any],
    steps_before: list[dict[str, Any]], use_profile_after: list[dict[str, Any]],
    use_copy_steps: list[dict[str, Any]], profile: dict[str, Any], steps_already_run: bool,
    apply_target: str = "host_player", apply_after: bool = False,
) -> dict[str, Any]:
    before_snap = snapshot_model_files()
    since_ts = time.time()
    clipboard_before = winops.get_clipboard_text()

    winops.focus_window(hwnd)
    if not steps_already_run:
        has_semantic = any(str(s.get("action", "")).startswith("fgui_") for s in steps_before)
        use_br = br if has_semantic else None
        result["stages"]["ui_before"] = _run_steps(steps_before, hwnd, bridge=use_br, allow_win32_fallback=bool(profile.get("calibrated", False)))

    # 事件驱动导入（替代固定 sleep + 全盘 rglob）：进程级单例 watcher 订阅游戏模型目录的
    # ReadDirectoryChangesW 事件；仅当事件后端不可用时退回原固定等待，保证不退化。
    watcher = import_events.get_watcher()
    watcher.drain()  # 丢弃导入前 UI 操作产生的历史事件
    result["stages"]["file_dialog"] = winops.fill_file_dialog(import_file, timeout=25.0)
    if watcher.backend == "win32":
        result["stages"]["import_start_event"] = import_events.wait_first_event(
            watcher, timeout_ms=int(profile.get("import_start_timeout_ms", 1500)))
    else:
        time.sleep(1.5)
        result["stages"]["import_start_event"] = {"triggered": False, "backend": "fallback_sleep"}

    # 清单基线在「确认导入设置」之前采样：LoadResourceLibModel_UGC 只返回 UI 已加载的资源库清单，
    # 进资源库前的调用恒为空，且列表加载有延迟 —— 必须等前置点击/选文件之后、点「确定」之前才可靠；
    # 若基线为空则无法区分历史模型，后续放弃 imported_model 捕获。
    imported_before = {e["id"] for e in list_imported_models()} if br is not None else set()
    result["stages"]["imported_before"] = sorted(imported_before)

    if use_profile_after:
        result["stages"]["ui_after"] = _run_steps(
            use_profile_after, hwnd, bridge=br if any(str(s.get("action", "")).startswith("fgui_") for s in use_profile_after) else None,
            allow_win32_fallback=True,
        )

    if watcher.backend == "win32":
        done = import_events.wait_for_import(
            before_snap, watcher,
            timeout_ms=int(profile.get("import_event_timeout_ms", 12000)),
            quiet_ms=int(profile.get("import_quiet_ms", 400)),
        )
        after_snap = done.pop("after_snap", {})
        result["stages"]["import_done_event"] = done
        result["stages"]["post_import_candidates"] = find_new_model_candidates(before_snap, after_snap=after_snap)
    else:
        time.sleep(float(profile.get("import_wait_sec", 5.0)))
        result["stages"]["import_done_event"] = {"triggered": False, "backend": "fallback_sleep"}
        result["stages"]["post_import_candidates"] = find_new_model_candidates(before_snap)

    model_strs: list[str] = []
    asset_ids: list[str] = []

    if use_copy_steps:
        copied = _capture_id_from_clipboard(use_copy_steps, hwnd, bridge=br)
        if copied:
            result["stages"]["clipboard_id"] = copied
            if copied.startswith("r2_"):
                asset_ids.append(copied)
                model_strs.extend(candidate_model_strings(copied))
            elif copied.startswith(("UGCObj_", "UGCOmod_", "UGCPackage_", "mob_", "item_")):
                model_strs.insert(0, copied)
            else:
                model_strs.extend(candidate_model_strings(copied))

    for m in result["stages"]["post_import_candidates"].get("model_str_candidates", []):
        if m.startswith("r2_"):
            asset_ids.append(m)
        else:
            model_strs.append(m)

    # 导入设置确认后从游戏 Lua 清单里取回刚生成的资源 ID（importmodel_s_<resId>）
    if br is not None:
        new_models = [e for e in list_imported_models() if e["id"] not in imported_before]
        base = Path(import_file).stem
        picked = None
        # 基线为空说明清单尚未加载（进资源库前 LoadResourceLibModel_UGC 恒返回空），此时无法区分历史模型，
        # 绝不能把已有条目当成本次导入结果（曾因此把 crate 的 ID 错登记给 lantern）。
        if imported_before:
            picked = next((e for e in new_models if e.get("modelname") == base), None)
            if picked is None and len(new_models) == 1:
                picked = new_models[0]
        if picked:
            res_id = picked.get("resId") or ""
            result["imported_model"] = picked
            result["imported_models_new"] = new_models
            if res_id:
                result["resource_id"] = res_id
            model_strs.insert(0, picked["id"])
            if res_id:
                model_strs.extend([f"UGCOmod_{res_id}", res_id])

    model_strs = list(dict.fromkeys(model_strs))
    asset_ids = list(dict.fromkeys(asset_ids))
    result["model_str_candidates"] = model_strs
    result["asset_id_candidates"] = asset_ids
    result["ok"] = True
    result["status"] = "import_triggered"
    result["import_since_ts"] = since_ts

    if apply_after and model_strs:
        try:
            result["stages"]["apply"] = br.call("set_model", {"target": apply_target, "candidates": model_strs[:10], "method": "auto"}, timeout=60)
            if result["stages"]["apply"].get("success"):
                result["model_str_used"] = result["stages"]["apply"].get("model_str")
        except Exception as e:
            result["stages"]["apply_error"] = str(e)

    if clipboard_before and clipboard_before != winops.get_clipboard_text():
        result["clipboard_note"] = "剪贴板已更新为导入相关文本"
    return result
