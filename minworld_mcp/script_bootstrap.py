"""Coordinate recipe engine + idempotent end-to-end Lua bridge auto-bootstrap via screen clicks."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import win32gui

from . import launcher, winops
from .bridge import FileBridge
from .config import REPO_ROOT, RUNTIME_DIR, get_config, get_lua_script

DEFAULT_RECIPE_PATH = REPO_ROOT / "profiles" / "script_bootstrap.default.json"
RUNTIME_RECIPE_PATH = RUNTIME_DIR / "script_bootstrap.json"

ALLOWED_RECIPE_OPS = {"click", "hotkey", "key", "paste_bridge", "save_editor", "sleep", "focus_game"}
ALLOWED_SECTIONS = {"pre_inject_steps", "inject_steps", "save_steps", "run_steps", "open_editor_steps"}


class RecipeError(ValueError):
    pass


def recipe_path() -> Path:
    cfg = get_config()
    p = str(cfg.get("script_recipe_path") or "").strip()
    if p:
        return Path(p)
    return RUNTIME_RECIPE_PATH if RUNTIME_RECIPE_PATH.exists() else DEFAULT_RECIPE_PATH


def load_recipe() -> dict[str, Any]:
    p = recipe_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        if p != DEFAULT_RECIPE_PATH and DEFAULT_RECIPE_PATH.exists():
            data = json.loads(DEFAULT_RECIPE_PATH.read_text(encoding="utf-8"))
            data["_load_fallback_note"] = f"自定义配方读取失败，已回退默认配方: {e}"
        else:
            raise
    validate_recipe(data)
    return data


def save_recipe(recipe: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in recipe.items() if not k.startswith("_")}
    validate_recipe(clean)
    target = RUNTIME_RECIPE_PATH if not str(get_config().get("script_recipe_path") or "").strip() else recipe_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean


def reset_recipe() -> dict[str, Any]:
    cfg = get_config()
    target = Path(cfg["script_recipe_path"]) if str(cfg.get("script_recipe_path") or "").strip() else RUNTIME_RECIPE_PATH
    if target.exists() and target.resolve() != DEFAULT_RECIPE_PATH.resolve():
        target.unlink()
    return load_recipe()


def _validate_coord_step(step: dict[str, Any], idx: int) -> None:
    mode = str(step.get("coord_mode", "ratio"))
    if mode not in ("ratio", "client_px"):
        raise RecipeError(f"第 {idx} 步 coord_mode 必须是 ratio 或 client_px，收到 {mode}")
    try:
        x, y = float(step.get("x")), float(step.get("y"))
    except Exception as e:
        raise RecipeError(f"第 {idx} 步缺少数值坐标 x, y") from e
    if mode == "ratio" and not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise RecipeError(f"第 {idx} 步 ratio 坐标必须在 [0,1] 之间，收到 ({x}, {y})")
    if mode == "client_px" and (x < 0 or y < 0):
        raise RecipeError(f"第 {idx} 步 client_px 坐标不能为负，收到 ({x}, {y})")


def validate_step(step: dict[str, Any], idx: int = 0) -> None:
    if not isinstance(step, dict):
        raise RecipeError(f"第 {idx} 步必须是对象(dict)")
    op = str(step.get("op") or "")
    if op not in ALLOWED_RECIPE_OPS:
        raise RecipeError(f"第 {idx} 步操作 {op!r} 不在允许列表 {sorted(ALLOWED_RECIPE_OPS)}")
    if op in ("click", "paste_bridge"):
        _validate_coord_step(step, idx)
    if op == "hotkey" and not str(step.get("combo") or "").strip():
        raise RecipeError(f"第 {idx} 步 hotkey 缺少 combo")
    if op == "key" and not str(step.get("key") or "").strip():
        raise RecipeError(f"第 {idx} 步 key 缺少 key 名称")
    if op == "sleep" and (int(step.get("ms", 200)) < 0 or int(step.get("ms", 200)) > 60000):
        raise RecipeError(f"第 {idx} 步 sleep ms 超出 0..60000 范围")


def validate_recipe(recipe: dict[str, Any]) -> None:
    if not isinstance(recipe, dict):
        raise RecipeError("配方根节点必须是 JSON 对象")
    for section in ALLOWED_SECTIONS:
        steps = recipe.get(section, [])
        if steps is None:
            continue
        if not isinstance(steps, list):
            raise RecipeError(f"配方字段 {section} 必须是数组")
        for i, s in enumerate(steps):
            validate_step(s, i)


def step_to_client_px(step: dict[str, Any], client_w: int, client_h: int) -> tuple[int, int]:
    mode = str(step.get("coord_mode", "ratio"))
    if mode == "ratio":
        return int(round(float(step["x"]) * client_w)), int(round(float(step["y"]) * client_h))
    return int(round(float(step["x"]))), int(round(float(step["y"])))


def expand_recipe_steps(recipe: dict[str, Any], client_w: int, client_h: int,
                        sections: list[str] | None = None, bridge_script: str | None = None) -> list[dict[str, Any]]:
    """Expand high-level recipe steps into concrete executor input steps at current client pixel size."""
    sections = sections or ["inject_steps"]
    expanded: list[dict[str, Any]] = []
    for sec in sections:
        if sec not in ALLOWED_SECTIONS:
            raise RecipeError(f"未知配方阶段: {sec}，可选 {sorted(ALLOWED_SECTIONS)}")
        for step in recipe.get(sec) or []:
            op = str(step.get("op"))
            after_ms = int(step.get("after_ms", 150))
            if op == "click":
                cx, cy = step_to_client_px(step, client_w, client_h)
                expanded.append({
                    "op": "click", "x": cx, "y": cy, "normalized": False, "space": "client_px",
                    "button": str(step.get("button", "left")), "clicks": int(step.get("clicks", 1)),
                    "focus": False, "after_ms": after_ms, "_section": sec, "_label": step.get("label", ""),
                })
            elif op == "paste_bridge":
                cx, cy = step_to_client_px(step, client_w, client_h)
                script = bridge_script if bridge_script is not None else get_lua_script()
                expanded.append({
                    "op": "click", "x": cx, "y": cy, "normalized": False, "space": "client_px",
                    "button": "left", "clicks": 1, "focus": False, "after_ms": 150,
                    "_section": sec, "_label": step.get("label", "点击代码编辑区"),
                })
                if bool(step.get("clear_existing", True)):
                    expanded.append({"op": "hotkey", "combo": "ctrl+a", "after_ms": 150, "_section": sec, "_label": "全选原有代码"})
                    expanded.append({"op": "sleep_ms", "ms": 120, "after_ms": 20, "_section": sec})
                expanded.append({
                    "op": "paste_text", "text": script, "after_ms": max(after_ms, 500),
                    "_section": sec, "_label": f"写入剪贴板并 Ctrl+V 粘贴 Lua 桥（{len(script)} 字符）",
                })
            elif op == "save_editor":
                save_sub = expand_recipe_steps(recipe, client_w, client_h, sections=["save_steps"], bridge_script=bridge_script)
                expanded.extend(save_sub)
            elif op == "hotkey":
                expanded.append({"op": "hotkey", "combo": str(step["combo"]), "after_ms": after_ms, "_section": sec, "_label": step.get("label", "")})
            elif op == "key":
                expanded.append({"op": "key", "key": str(step["key"]), "count": int(step.get("count", 1)), "after_ms": after_ms, "_section": sec, "_label": step.get("label", "")})
            elif op == "sleep":
                expanded.append({"op": "sleep_ms", "ms": int(step.get("ms", 500)), "after_ms": after_ms, "_section": sec, "_label": step.get("label", "")})
            elif op == "focus_game":
                expanded.append({"op": "focus_game", "after_ms": after_ms, "_section": sec, "_label": "聚焦游戏窗口"})
    # Strip internal metadata before passing to input helper whitelist (helper ignores unknown keys, keep clean)
    clean = []
    for e in expanded:
        clean.append({k: v for k, v in e.items() if not k.startswith("_")})
    return clean


def describe_steps_for_dry_run(recipe: dict[str, Any], client_w: int, client_h: int, sections: list[str]) -> list[dict[str, Any]]:
    script = get_lua_script()
    expanded = expand_recipe_steps(recipe, client_w, client_h, sections=sections, bridge_script=script)
    out = []
    for e in expanded:
        item = dict(e)
        if "text" in item:
            item["text"] = f"<Lua bridge script: {len(e['text'])} chars, sha_prefix={hash(e['text']) & 0xffffffff:08x}>"
        out.append(item)
    return out


def execute_input_steps(steps: list[dict[str, Any]], hwnd: int | None, mode: str, focus_first: bool = True) -> list[dict[str, Any]]:
    """Execute steps locally (MCP process) or remotely via elevated helper, with focus on game beforehand."""
    if not steps:
        return []
    if mode == "helper":
        from .input_helper import helper_focus, helper_sequence
        if hwnd:
            try:
                helper_focus(hwnd)
            except Exception:
                pass
        res = helper_sequence(steps, hwnd=hwnd, timeout=180.0)
        return res.get("details") or []
    # local execution inside MCP process
    out = []
    with winops.thread_dpi_v2():
        if hwnd and focus_first:
            try:
                winops.focus_window(hwnd)
            except Exception:
                pass
        for i, st in enumerate(steps):
            op = st["op"]
            if op == "click":
                r = winops.click_at(
                    hwnd=hwnd, x=st["x"], y=st["y"], normalized=False, space="client_px",
                    button=st.get("button", "left"), clicks=st.get("clicks", 1),
                    focus=False, strict=True,
                )
                out.append({"i": i, "op": op, "result": r})
            elif op == "hotkey":
                winops.hotkey(st["combo"])
                out.append({"i": i, "op": op, "combo": st["combo"]})
            elif op == "key":
                for _ in range(int(st.get("count", 1))):
                    winops.press_key(st["key"])
                out.append({"i": i, "op": op, "key": st["key"]})
            elif op == "paste_text":
                winops.set_clipboard_text(st["text"])
                time.sleep(0.12)
                winops.hotkey("ctrl+v")
                out.append({"i": i, "op": op, "chars": len(st["text"])})
            elif op == "sleep_ms":
                time.sleep(max(0, st.get("ms", 200)) / 1000.0)
                out.append({"i": i, "op": op, "ms": st.get("ms", 200)})
            elif op == "focus_game" and hwnd:
                winops.focus_window(hwnd)
                out.append({"i": i, "op": op, "hwnd": hwnd})
            time.sleep(max(0, int(st.get("after_ms", 120))) / 1000.0)
    return out


def check_bridge_alive() -> dict[str, Any]:
    br = FileBridge()
    st = br.status()
    if not st.get("online"):
        return {"online": False, "status": st}
    try:
        pong = br.call("ping", {}, timeout=3.0)
        return {"online": True, "ping": pong, "status": st}
    except Exception as e:
        return {"online": False, "status": st, "ping_error": str(e)}


def editor_live_background() -> tuple[bytes | None, dict[str, Any]]:
    """Read the live Script Editor background capture written by MiniWorld's WebView host.

    Located at <game_data_root>/ugc/ScriptEditor/WebViewBG.png. Useful for viewing the script editor
    even when the main window is minimized (refreshes while editor host renders).
    """
    cfg = get_config()
    data_dir = Path(str(cfg.get("game_data_dir") or ""))
    # config game_data_dir points to .../miniworddata112/data
    candidates = [
        data_dir / "ugc" / "ScriptEditor" / "WebViewBG.png",
        data_dir.parent / "data" / "ugc" / "ScriptEditor" / "WebViewBG.png",
    ]
    for p in candidates:
        if p.exists():
            st = p.stat()
            age = time.time() - st.st_mtime
            return p.read_bytes(), {
                "ok": True, "path": str(p), "width_px": 1120, "height_px": 765,
                "size_bytes": st.st_size, "mtime": st.st_mtime, "age_seconds": round(age, 1),
                "fresh_within_30s": age < 30.0,
                "note": "WebViewBG.png 是游戏内嵌脚本编辑器宿主定期刷新的背景帧；坐标基于编辑器面板自身像素空间（非客户区 client_px）。",
            }
    return None, {"ok": False, "error": "未找到 WebViewBG.png（说明当前尚未打开过内置 Lua 脚本编辑器面板）"}


def auto_bootstrap_bridge(
    launch_game_if_missing: bool = True,
    allow_uac: bool = False,
    uac_timeout: float = 90.0,
    game_launch_timeout: float = 150.0,
    bridge_wait_timeout: float = 45.0,
    run_after_inject: bool = True,
    inject_if_editor_open: bool = True,
    dry_run: bool = False,
    hwnd: int | None = None,
    use_official_mcp: bool = True,
    click_run_with_helper: bool = False,
) -> dict[str, Any]:
    """Idempotent full auto bootstrap:
    1) Bridge already online? return immediately without touching UI.
    2) Launch MiniWorld if not running; restore/focus window.
    3) Screen-click recipe to select code area, Ctrl+A, paste fresh bridge.lua, save (and click Run).
    4) Poll Lua bridge online & ping roundtrip to verify closed loop.
    """
    t0 = time.monotonic()
    result: dict[str, Any] = {
        "ok": False, "dry_run": dry_run, "stages": {},
        "recipe_path": str(recipe_path()),
    }

    # 1. Idempotent fast path
    alive = check_bridge_alive()
    result["stages"]["precheck_bridge"] = alive
    if alive.get("online"):
        result.update({"ok": True, "already_online": True, "bridge_online": True, "stage": "already_online"})
        return result

    recipe = load_recipe()
    result["recipe_description"] = recipe.get("description", "")

    # For dry_run when game window is minimized/missing, use reference size from recipe
    if dry_run:
        cur_hwnd = hwnd or launcher.find_game_window_safe()
        cw, ch = int(recipe["ref_client_size"][0]), int(recipe["ref_client_size"][1])
        client_origin = [0, 0]
        if cur_hwnd:
            geo = winops.get_client_geometry(cur_hwnd)
            cw = geo["client_size"][0] if geo["client_size"][0] > 0 else cw
            ch = geo["client_size"][1] if geo["client_size"][1] > 0 else ch
            client_origin = geo["client_origin_screen"]
        planned = describe_steps_for_dry_run(
            recipe, cw, ch,
            sections=["pre_inject_steps", "inject_steps", "save_steps"] + (["run_steps"] if run_after_inject else []),
        )
        result.update({
            "ok": True, "stage": "dry_run_plan", "client_size_px": [cw, ch], "client_origin_screen": client_origin,
            "planned_input_steps": planned,
            "preferred_headless_route": "若游戏已启动并监听 127.0.0.1:7800/mcp，默认优先走官方内置 MCP create_script_component 无头写入 Lua 桥（无需鼠标坐标和 UAC）。",
        })
        return result

    # 1.5 Headless preferred path: MiniWorld built-in official MCP at 127.0.0.1:7800/mcp
    if use_official_mcp:
        from .official_mcp import OfficialMCPClient
        om = OfficialMCPClient()
        if om.is_available():
            try:
                inj = om.inject_bridge_script()
                result["stages"]["official_mcp_inject"] = inj
                # Poll briefly in case component started immediately in current runtime
                short_deadline = time.monotonic() + min(8.0, max(2.0, bridge_wait_timeout))
                while time.monotonic() < short_deadline:
                    la = check_bridge_alive()
                    if la.get("online"):
                        result.update({
                            "ok": True, "bridge_online": True, "method": "official_mcp_headless",
                            "component_id": inj.get("component_id"), "verified_ping": la.get("ping"),
                            "stage": "bridge_online", "elapsed_seconds": round(time.monotonic() - t0, 1),
                        })
                        return result
                # Code is persisted; offer optional screen click run if helper already running (no UAC prompt by default)
                helper_running = False
                try:
                    from .input_helper import helper_status
                    helper_running = bool(helper_status().get("running"))
                except Exception:
                    pass
                pending = {
                    "code_persisted_in_map": True,
                    "component_id": inj.get("component_id"),
                    "bridge_online_now": False,
                    "reason": "代码已通过官方 MCP 无头写入并挂载世界节点并保存；当前地图会话是先前已启动的，需要重新运行/重开地图一次让新组件启动（或点编辑器运行按钮）。",
                    "options": [
                        "在游戏里点一次「重新运行/重开地图」（或重启地图）后调用 mw_ping 即可确认桥上线；",
                        "如果已启动提权输入小助手，可传 click_run_with_helper=True 尝试通过屏幕坐标点击运行按钮；",
                        "下次打开此地图时脚本会自动运行，无需再次注入（可用 use_official_mcp=False 强制走纯屏幕坐标粘贴路径）。",
                    ],
                }
                if click_run_with_helper and helper_running:
                    # Use screen coordinate run_steps to click run button via helper
                    h_cur = launcher.find_game_window_safe()
                    if h_cur:
                        geo = winops.get_client_geometry(h_cur)
                        expanded = expand_recipe_steps(recipe, geo["client_size"][0], geo["client_size"][1],
                                                      sections=["run_steps"], bridge_script=get_lua_script())
                        try:
                            execute_input_steps(expanded, hwnd=h_cur, mode="helper")
                            click_deadline = time.monotonic() + min(30.0, bridge_wait_timeout)
                            while time.monotonic() < click_deadline:
                                la = check_bridge_alive()
                                if la.get("online"):
                                    result.update({
                                        "ok": True, "bridge_online": True, "method": "official_mcp_plus_screen_run",
                                        "stage": "bridge_online", "component_id": inj.get("component_id"),
                                    })
                                    return result
                            pending["helper_run_click_tried"] = True
                        except Exception as e:
                            pending["helper_run_click_error"] = str(e)
                result.update({
                    "ok": True, "partial_success": True, "method": "official_mcp_headless",
                    "stage": "code_injected_waiting_map_run", "bridge_online": False, **pending,
                })
                return result
            except Exception as e:
                result["stages"]["official_mcp_inject"] = {"ok": False, "error": str(e), "fallback": "coordinate_recipe"}

    # 2. Ensure game is running (screen coordinate recipe fallback / explicit non-official route)
    h, launch_meta = launcher.ensure_game_window(launch_if_missing=launch_game_if_missing, timeout=game_launch_timeout)
    result["stages"]["game_launch"] = launch_meta
    if not h:
        result.update({
            "stage": "game_launch", "error": {
                "code": "GAME_WINDOW_NOT_FOUND",
                "message": f"游戏窗口未在超时内出现（uac_prompt_visible={launch_meta.get('uac_prompt_visible')}）。若有 UAC 或登录弹窗请先确认；也可先用 mw_game_launch 检查登录状态。",
            },
        })
        return result

    # 3. Restore window foreground (Alt+Tab works cross-IL even before helper approval)
    try:
        restore_info = launcher.restore_game_window(h, allow_uac=False, uac_timeout=10.0)
        result["stages"]["window_restore"] = restore_info
    except Exception as e:
        result["stages"]["window_restore"] = {"restored": False, "error": str(e)}

    # Choose local vs helper input execution based on target integrity level
    game_st = launcher.game_status()
    need_elevated_input = bool(game_st.get("game_high_integrity")) and not winops.python_is_admin()
    mode = "local"
    helper_meta: dict[str, Any] = {}
    if need_elevated_input:
        from .input_helper import ensure_helper, HelperError
        try:
            _st, helper_meta = ensure_helper(allow_uac=allow_uac, uac_timeout=uac_timeout)
            mode = "helper"
            result["stages"]["input_helper"] = {"mode": "helper", **helper_meta}
        except HelperError as e:
            png, shot_path, _meta = _safe_screenshot(h)
            result.update({
                "stage": "input_permission",
                "error": {"code": e.code, "message": str(e)},
                "screenshot_path": shot_path,
                "_screenshot_png": png,
                "next_actions": [
                    "最省事（无需鼠标与提权）：若游戏已开新版内置官方 MCP，设 use_official_mcp=True 即可直接无头写入脚本代码；",
                    f"坚持纯屏幕坐标路径：请用户在资源管理器右键以管理员身份运行 {input_helper.generate_manual_launcher_bat()}（黑窗口保持开启），然后重试；",
                    "或以管理员身份运行 AI 外壳后重试；或手动粘贴一次 mw_bridge_get_script 的脚本。",
                ],
            })
            return result

    result["input_mode"] = mode

    def run_stage(name: str, sections: list[str]) -> bool:
        geo = winops.get_client_geometry(h)
        cw, ch = geo["client_size"]
        script = get_lua_script()
        expanded = expand_recipe_steps(recipe, cw, ch, sections=sections, bridge_script=script)
        try:
            details = execute_input_steps(expanded, hwnd=h, mode=mode)
            result["stages"][name] = {"ok": True, "sections": sections, "executed_steps": len(details), "client_size_px": [cw, ch]}
            return True
        except Exception as e:
            png, shot_path, _m = _safe_screenshot(h)
            result.update({
                "stage": name,
                "error": {"code": "RECIPE_EXEC_FAILED", "message": f"{type(e).__name__}: {e}"},
                "screenshot_path": shot_path, "_screenshot_png": png,
                "hint": "坐标点击中途失败或被 UIPI 拦截。请查看随附截图，使用 mw_script_recipe(action='set_step') 修正坐标或先通过视觉操作把脚本编辑器调到前台。",
            })
            return False

    # 4. Inject Lua bridge code via screen click coordinates
    if not inject_if_editor_open:
        result.update({"stage": "editor_opening", "error": {"code": "NOT_IMPLEMENTED_AUTO", "message": "当前未标定从大厅/地图内打开脚本面板的坐标，请先人工或视觉方式打开世界节点 Lua 脚本面板后再调用。"}})
        return result

    if recipe.get("open_editor_steps"):
        if not run_stage("open_editor", ["open_editor_steps"]):
            return result
        time.sleep(0.8)

    if not run_stage("pre_inject", ["pre_inject_steps"]):
        return result
    if not run_stage("inject_code", ["inject_steps"]):
        return result
    # Save code explicitly (if not already inside inject_steps via save_editor)
    if not any(s.get("op") == "save_editor" for s in recipe.get("inject_steps", [])):
        if not run_stage("save_code", ["save_steps"]):
            return result

    png_after_inject, path_after_inject, _ = _safe_screenshot(h)
    result["screenshot_after_inject"] = str(path_after_inject) if path_after_inject else None

    # 5. Run script if requested
    if run_after_inject and recipe.get("run_steps"):
        if not run_stage("click_run", ["run_steps"]):
            return result
        time.sleep(1.0)

    # 6. Poll bridge online & ping verification
    deadline = time.monotonic() + max(5.0, float(bridge_wait_timeout))
    last_alive: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last_alive = check_bridge_alive()
        if last_alive.get("online"):
            png_ok, path_ok, _ = _safe_screenshot(h)
            result.update({
                "ok": True, "bridge_online": True, "verified_ping": last_alive.get("ping"),
                "stage": "bridge_online", "elapsed_seconds": round(time.monotonic() - t0, 1),
                "final_screenshot": str(path_ok) if path_ok else None,
                "screenshot_png_final": png_ok,
            })
            return result
        time.sleep(1.0)

    png, shot_path, _ = _safe_screenshot(h)
    result.update({
        "stage": "wait_bridge_online",
        "last_bridge_check": last_alive,
        "screenshot_path": str(shot_path) if shot_path else None,
        "_screenshot_png": png,
        "error": {
            "code": "BRIDGE_ONLINE_TIMEOUT",
            "message": f"已执行屏幕坐标注入、保存与运行点击，但在 {bridge_wait_timeout:.0f}s 内 Lua 桥未上线。",
        },
        "next_actions": [
            "查看随附截图确认代码是否已粘贴进编辑器、是否弹出语法错误弹窗、是否需点击「运行地图」或切换节点；",
            "用 mw_ui_screenshot + mw_ui_click 直接在当前截图像素坐标上点击正确按钮；",
            "把正确按钮的 client_px 坐标通过 mw_script_recipe(action='set_step') 固化进配方，下次一键全自动。",
        ],
    })
    return result


def _safe_screenshot(hwnd: int) -> tuple[bytes | None, Path | None, dict[str, Any]]:
    try:
        return winops.screenshot_game(hwnd=hwnd)
    except Exception as e:
        return None, None, {"error": str(e)}


def manage_recipe(
    action: str = "get", section: str = "inject_steps", index: int = -1,
    step: dict[str, Any] | None = None, steps: list[dict[str, Any]] | None = None,
    client_w: int = 0, client_h: int = 0,
) -> dict[str, Any]:
    """Read/update named coordinate recipe sections. client_px input steps auto-converted to ratio when client size given."""
    if action == "reset":
        return {"ok": True, "recipe": reset_recipe(), "recipe_path": str(recipe_path())}
    recipe = load_recipe()
    if action == "get":
        return {"ok": True, "recipe": recipe, "recipe_path": str(recipe_path()), "ref_client_size": recipe.get("ref_client_size")}
    if action not in ("set_steps", "append_step", "set_step"):
        raise RecipeError(f"未知 action: {action}（支持 get / set_steps / append_step / set_step / reset）")
    if section not in ALLOWED_SECTIONS:
        raise RecipeError(f"section 必须是 {sorted(ALLOWED_SECTIONS)} 之一")

    def norm(s: dict[str, Any]) -> dict[str, Any]:
        s = dict(s)
        if s.get("coord_mode") == "client_px" and client_w > 0 and client_h > 0:
            s["x"] = round(float(s["x"]) / client_w, 8)
            s["y"] = round(float(s["y"]) / client_h, 8)
            s["coord_mode"] = "ratio"
            s["source_client_px"] = [client_w, client_h]
        validate_step(s, 0)
        return s

    if action == "set_steps":
        if not isinstance(steps, list):
            raise RecipeError("set_steps 需要提供 steps 列表")
        recipe[section] = [norm(s) for s in steps]
    elif action == "append_step":
        if not isinstance(step, dict):
            raise RecipeError("append_step 需要提供 step 对象")
        recipe.setdefault(section, []).append(norm(step))
    elif action == "set_step":
        if not isinstance(step, dict):
            raise RecipeError("set_step 需要提供 step 对象")
        arr = recipe.setdefault(section, [])
        idx = int(index)
        if idx < 0:
            idx = len(arr) + idx
        if idx < 0 or idx >= len(arr):
            raise RecipeError(f"index {index} 超出 {section} 长度 {len(arr)}")
        arr[idx] = norm(step)
    saved = save_recipe(recipe)
    return {"ok": True, "saved": True, "recipe_path": str(recipe_path()), "section": section, "section_steps": saved.get(section)}
