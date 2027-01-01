"""FGUI semantic orchestration & Set-of-Mark image overlays backed by the native bridge adapter.

Coordinate model:
- Lua FGUI nodes live in FGUI logical space (`fgui`).
- Win32 screenshots in winops.screenshot_game use client physical pixels (`client_px`).
- We convert between them via Lua `ui_coord_convert` using live GRoot size and Win32 client size,
  and draw numbered overlays onto the returned image pixels (never mutating game UI).
"""
from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from . import winops


def find_nodes(bridge: Any, selector: dict[str, Any], limit: int = 50) -> list[dict[str, Any]]:
    p = {k: v for k, v in selector.items() if v not in (None, "")}
    p["limit"] = limit
    res = bridge.call("ui_find", p, timeout=15)
    if isinstance(res, dict) and res.get("success"):
        return list(res.get("matches") or [])
    return []


def wait_find_nodes(
    bridge: Any, selector: dict[str, Any], timeout_sec: float = 8.0, poll_sec: float = 0.35
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout_sec
    last: list[dict[str, Any]] = []
    while True:
        try:
            last = find_nodes(bridge, selector)
            if last:
                return last
        except Exception:
            raise
        if time.monotonic() >= deadline:
            return last
        time.sleep(poll_sec)


def click_selector(
    bridge: Any, selector: dict[str, Any], timeout_sec: float = 8.0, index: int = 0, confirm: bool = False
) -> dict[str, Any]:
    matches = wait_find_nodes(bridge, selector, timeout_sec=timeout_sec)
    if not matches:
        return {
            "ok": False, "success": False, "error_code": "NOT_FOUND",
            "error": f"在 {timeout_sec}s 内未在 FGUI 界面树中找到匹配 {selector} 的控件",
            "method": "fgui_semantic",
        }
    idx = min(max(int(index), 0), len(matches) - 1)
    target = matches[idx]
    act = bridge.call("ui_act", {"target": target, "op": "click", "confirm": confirm}, timeout=15)
    ok = bool(isinstance(act, dict) and act.get("success"))
    file_dialog_open = False
    # 点击「导入本地资源」后游戏主线程会进入模态文件对话框，ui_act 可能等不到 Lua 回包；
    # 若系统文件框已弹出，则视为点击成功，交由后续 fill_file_dialog 接管。
    if not ok and isinstance(act, dict) and act.get("stage") == "timeout":
        try:
            from . import winops
            file_dialog_open = winops.find_file_dialog(timeout=1.5) is not None
        except Exception:
            pass
        ok = file_dialog_open
    return {
        "ok": ok,
        "method": "fgui_simulateClick",
        "matched_count": len(matches),
        "target": target,
        "act_result": act,
        "file_dialog_open": file_dialog_open,
        "inside_lua": True,
        "bypass_uipi": True,
    }


def run_semantic_steps(
    bridge: Any, steps: list[dict[str, Any]], hwnd: int | None = None
) -> list[dict[str, Any]]:
    """Execute steps supporting semantic FGUI selectors plus precise Win32 fallback.

    Step forms:
      {"action":"fgui_click", "text":"资源库", "index":0, "wait_timeout_sec":8}
      {"action":"fgui_set",  "text":"目标输入文本", "name":"输入框名称"}
      {"action":"click", "x":0.5, "y":0.5, "space":"client_px"}   # Win32 客户区物理像素兜底
      {"action":"hotkey", "combo":"ctrl+a"} / {"action":"key", "key":"ENTER"}
    """
    log = []
    for step in steps:
        action = step.get("action", "click")
        try:
            if action in ("fgui_click", "fgui_find_click") or (action == "click" and (step.get("text") or step.get("fgui_text"))):
                sel = {
                    "text": step.get("fgui_text") or step.get("text"),
                    "name": step.get("name") if step.get("match_by_name") else step.get("fgui_name"),
                    "cls": step.get("fgui_cls") or step.get("cls"),
                    "path": step.get("fgui_path"),
                    "root": step.get("fgui_root"),
                }
                # 兼容 {"name":"open_btn"} 仅作步骤备注的写法：只有 match_by_name 时才拿 name 匹配
                sel = {k: v for k, v in sel.items() if v}
                r = click_selector(
                    bridge, sel, timeout_sec=float(step.get("wait_timeout_sec", 8.0)),
                    index=int(step.get("index", 0)), confirm=bool(step.get("confirm", False)),
                )
                if not r.get("ok") and isinstance(step.get("fallback"), dict):
                    fb = dict(step["fallback"])
                    fb.setdefault("action", "click")
                    fb.setdefault("space", "client_px")
                    r["fallback_result"] = _run_win32_step(fb, hwnd)
                    r["ok"] = True
                log.append({"name": step.get("name"), "action": "fgui_click", "ok": bool(r.get("ok")), **r})
            elif action == "fgui_wait":
                sel = {
                    "text": step.get("fgui_text") or step.get("text"),
                    "name": step.get("name") if step.get("match_by_name") else step.get("fgui_name"),
                    "cls": step.get("fgui_cls") or step.get("cls"),
                    "path": step.get("fgui_path"),
                    "root": step.get("fgui_root"),
                }
                sel = {k: v for k, v in sel.items() if v}
                matches = wait_find_nodes(bridge, sel, timeout_sec=float(step.get("wait_timeout_sec", 8.0)))
                log.append({"name": step.get("name"), "action": "fgui_wait", "ok": bool(matches), "matched_count": len(matches)})
            elif action == "fgui_set":
                sel = {"name": step.get("target_name"), "text": step.get("target_text"), "cls": "TextInput"}
                sel = {k: v for k, v in sel.items() if v}
                matches = wait_find_nodes(bridge, sel, timeout_sec=float(step.get("wait_timeout_sec", 6.0)))
                target = matches[0] if matches else None
                act = bridge.call("ui_act", {"target": target or {"path": step.get("path")}, "op": "set", "text": str(step.get("value", step.get("text", ""))), "notify": True}, timeout=15) if (target or step.get("path")) else {"success": False, "error": "input not found"}
                log.append({"name": step.get("name"), "action": "fgui_set", "ok": bool(act.get("success")), "act_result": act})
            else:
                log.append({"name": step.get("name"), "ok": True, **_run_win32_step(step, hwnd)})
        except Exception as e:
            log.append({"name": step.get("name"), "ok": False, "error": str(e)})
            if not step.get("optional", False):
                raise
        time.sleep(float(step.get("wait_sec", 0.6)))
    return log


def _run_win32_step(step: dict[str, Any], hwnd: int | None) -> dict[str, Any]:
    action = step.get("action", "click")
    if action == "key":
        winops.press_key(str(step.get("key", "ENTER")))
        return {"key": step.get("key")}
    if action == "hotkey":
        winops.hotkey(str(step.get("combo", "ctrl+v")), hwnd=hwnd)
        return {"hotkey": step.get("combo")}
    r = winops.click_at(
        hwnd=hwnd, x=float(step.get("x", 0.5)), y=float(step.get("y", 0.5)),
        normalized=bool(step.get("normalized", True)), button=str(step.get("button", "left")),
        clicks=int(step.get("clicks", 1)), space=str(step.get("space", "client_px")),
    )
    return r


def _draw_markers_on_image(
    png_bytes: bytes, items: list[dict[str, Any]]
) -> tuple[bytes, list[dict[str, Any]]]:
    """Draw numbered Set-of-Mark boxes on screenshot pixels (client_px space)."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    draw = ImageDraw.Draw(img)
    mapping = []
    palette = [(255, 60, 60), (60, 200, 255), (60, 220, 100), (255, 180, 0), (200, 90, 255), (255, 100, 200)]
    for i, it in enumerate(items, start=1):
        cx, cy = float(it["center_client_px"][0]), float(it["center_client_px"][1])
        rw, rh = float(it.get("w_client_px", 80)), float(it.get("h_client_px", 32))
        x1, y1 = int(round(cx - rw / 2)), int(round(cy - rh / 2))
        x2, y2 = int(round(cx + rw / 2)), int(round(cy + rh / 2))
        x1, y1 = max(0, x1), max(0, y1)
        color = palette[(i - 1) % len(palette)]
        draw.rectangle([x1, y1, max(x1 + 2, x2), max(y1 + 2, y2)], outline=color, width=2)
        label = str(i)
        bx1, by1 = x1, max(0, y1 - 18)
        draw.rectangle([bx1, by1, bx1 + 16 + len(label) * 6, by1 + 17], fill=color)
        draw.text((bx1 + 3, by1 + 2), label, fill=(0, 0, 0))
        mapping.append({
            "index": i, "ref": it.get("ref"), "path": it.get("path"), "name": it.get("name"),
            "text": it.get("text"), "fgui_center": it.get("fgui_center"),
            "client_px_center": [round(cx, 1), round(cy, 1)],
            "click_hint": f"mw_fgui_act(op='click', ref='{it.get('ref')}') 或 mw_ui_click(x={cx:.0f}, y={cy:.0f}, normalized=False, space='client_px')",
        })
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), mapping


def capture_game_screenshot(
    bridge: Any, width: int | None = None, height: int | None = None,
    mark_targets: list[dict[str, Any]] | None = None, try_engine: bool = True, scope: str = "client",
) -> tuple[bytes, dict[str, Any]]:
    """Capture screenshot via engine (if available, non-invasive) or Win32 DPI-aware client grab.

    Returns (png_bytes, metadata) with numbered overlay mapping when mark_targets supplied.
    """
    client_meta = None
    try:
        hwnd = winops.find_game_window()
        geo = winops.get_client_geometry(hwnd)
        client_meta = geo
    except Exception as e:
        geo = None
        client_meta = {"error": str(e)}

    engine_bytes = None
    engine_info = None
    if try_engine:
        try:
            shot = bridge.call("ui_shot", {"width": width or 0, "height": height or 0}, timeout=15)
            engine_info = shot
            if isinstance(shot, dict) and shot.get("success") and shot.get("path"):
                p = Path(shot["path"])
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if p.exists() and p.stat().st_size > 200:
                        data = p.read_bytes()
                        if data.startswith(b"\x89PNG") and data.endswith(b"IEND\xaeB`\x82"):
                            engine_bytes = data
                        try:
                            p.unlink()
                        except OSError:
                            pass
                        break
                    time.sleep(0.2)
        except Exception as e:
            engine_info = {"error": str(e)}

    source = "win32_client"
    if engine_bytes is not None:
        png_bytes = engine_bytes
        source = "engine_snapshot"
        size_wh = _png_dimensions(engine_bytes)
    else:
        png_bytes, _saved, shot_meta = winops.screenshot_game(scope=scope)
        size_wh = [shot_meta["width"], shot_meta["height"]]
        source = "win32_client"

    mark_mapping = []
    if mark_targets and client_meta and geo and not geo.get("iconic") and geo.get("client_size", [0])[0] > 0:
        cw, ch = geo["client_size"]
        ox, oy = geo["client_origin_screen"]
        conv_items = []
        for t in mark_targets[:40]:
            r = t.get("rect") or {}
            center = t.get("center") or {"x": float(r.get("x", 0)) + float(r.get("w", 0)) / 2, "y": float(r.get("y", 0)) + float(r.get("h", 0)) / 2}
            try:
                conv = bridge.call("ui_coord_convert", {
                    "space": "fgui", "x": center["x"], "y": center["y"],
                    "client_w": cw, "client_h": ch, "client_origin_x": ox, "client_origin_y": oy,
                }, timeout=10)
                if conv.get("success"):
                    # 若截图来自引擎且分辨率与 client 不同，按比例缩放到图像像素
                    sx = size_wh[0] / float(cw or 1)
                    sy = size_wh[1] / float(ch or 1)
                    ccx = conv["client_px"]["x"] * sx
                    ccy = conv["client_px"]["y"] * sy
                    conv_items.append({
                        "ref": t.get("ref"), "path": t.get("path"), "name": t.get("name"), "text": t.get("text"),
                        "center_client_px": [ccx, ccy],
                        "w_client_px": float(r.get("w", 80)) * (cw / max(conv["fgui_root_size"]["w"] or cw, 1)) * sx,
                        "h_client_px": float(r.get("h", 30)) * (ch / max(conv["fgui_root_size"]["h"] or ch, 1)) * sy,
                        "fgui_center": center,
                    })
            except Exception:
                continue
        png_bytes, mark_mapping = _draw_markers_on_image(png_bytes, conv_items)

    meta = {
        "source": source, "image_size": size_wh, "engine_info": engine_info,
        "client_geometry": client_meta,
        "pixel_space": "client_px" if source == "win32_client" else "engine_image_px",
        "marks": mark_mapping,
    }
    return png_bytes, meta


def _png_dimensions(data: bytes) -> list[int]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return [int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")]
    return [0, 0]
