"""Windows window, screenshot, input and native file dialog helpers (pywin32)."""
from __future__ import annotations

import ctypes
import time
from pathlib import Path
from typing import Any

import win32api
import win32clipboard
import win32con
import win32gui
import win32process
import pywintypes
from PIL import ImageGrab

from .config import get_config, RUNTIME_DIR

user32 = ctypes.windll.user32


def enable_dpi_awareness() -> bool:
    """启用 Per-Monitor DPI Awareness V2，使 GetClientRect / ClientToScreen / 截图 / 鼠标注入全部处于物理像素空间。

    在 150% 缩放（DPI=144）的机器上，若进程非 DPI 感知，Windows 会把窗口矩形虚拟化为 2/3 尺寸，
    导致“截图上的像素位置”和“鼠标点击位置”差 1.5 倍。此函数必须在任何窗口操作前调用。
    """
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except Exception:
        pass
    try:
        hr = ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        if hr == 0:
            return True
    except Exception:
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


DPI_AWARE = enable_dpi_awareness()


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long), ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint),
        ("dwFlags", ctypes.c_uint), ("time", ctypes.c_uint), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint), ("u", _INPUT_U)]

VK_MAP = {
    "ENTER": win32con.VK_RETURN, "RETURN": win32con.VK_RETURN, "ESC": win32con.VK_ESCAPE,
    "ESCAPE": win32con.VK_ESCAPE, "TAB": win32con.VK_TAB, "SPACE": win32con.VK_SPACE,
    "UP": win32con.VK_UP, "DOWN": win32con.VK_DOWN, "LEFT": win32con.VK_LEFT, "RIGHT": win32con.VK_RIGHT,
    "BACKSPACE": win32con.VK_BACK, "DELETE": win32con.VK_DELETE, "HOME": win32con.VK_HOME,
    "END": win32con.VK_END, "CTRL": win32con.VK_CONTROL, "SHIFT": win32con.VK_SHIFT, "ALT": win32con.VK_MENU,
    "A": 0x41, "C": 0x43, "V": 0x56, "X": 0x58, "L": 0x4C, "N": 0x4E,
}
for _i in range(1, 13):
    VK_MAP[f"F{_i}"] = getattr(win32con, f"VK_F{_i}")


def set_clipboard_text(text: str) -> None:
    last_err = None
    for _ in range(8):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
            return
        except Exception as e:  # 剪贴板可能被占用
            last_err = e
            time.sleep(0.05)
    raise RuntimeError(f"无法写入剪贴板: {last_err}")


def get_clipboard_text() -> str:
    for _ in range(8):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return ""
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.05)
    return ""


def list_windows() -> list[dict[str, Any]]:
    out = []

    def cb(hwnd: int, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                out.append({"hwnd": hwnd, "title": title, "pid": pid, "rect": win32gui.GetWindowRect(hwnd)})

    win32gui.EnumWindows(cb, None)
    return out


def _exe_name_by_pid(pid: int) -> str:
    try:
        h = win32api.OpenProcess(0x0400 | 0x0010, False, pid)
        try:
            return Path(win32process.GetModuleFileNameEx(h, 0)).name
        finally:
            win32api.CloseHandle(h)
    except Exception:
        return ""


def _window_info(hwnd: int) -> dict[str, Any]:
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    return {"hwnd": hwnd, "title": win32gui.GetWindowText(hwnd), "rect": [l, t, r, b],
            "class": win32gui.GetClassName(hwnd), "iconic": bool(win32gui.IsIconic(hwnd))}


def find_game_window(title_hint: str | None = None, hwnd: int | None = None) -> int:
    """按标题与 WinPlayer 类名锁定游戏主窗口（兼容反作弊保护导致无法读取 PID 进程路径）。"""
    cfg = get_config()
    title_hint = title_hint or cfg.get("window_title", "迷你世界")
    if hwnd:
        if win32gui.IsWindow(hwnd):
            return hwnd
        raise RuntimeError(f"窗口句柄 {hwnd} 不存在")

    candidates = []

    def cb(w, _):
        t = win32gui.GetWindowText(w)
        if not t:
            return
        cls = win32gui.GetClassName(w)
        score = 0
        if t == title_hint:
            score += 80
        elif title_hint in t:
            score += 30
        if t == "迷你世界" and cls == "WinPlayer":
            score += 120
        if not win32gui.IsWindowVisible(w):
            score -= 100
        if score > 0:
            candidates.append((score, w))

    win32gui.EnumWindows(cb, None)
    if not candidates:
        raise RuntimeError("未找到迷你世界游戏窗口（请确认游戏已启动并登录到大厅或地图内）")
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    if win32gui.IsIconic(hwnd) or (l <= -10000 and r - l < 200):
        # 最小化窗口的 GetWindowRect 返回 (-21333,-21333) 伪坐标，回退到正常位置尺寸
        _flags, _show, _minp, _maxp, rcNormal = win32gui.GetWindowPlacement(hwnd)
        l, t, r, b = rcNormal
    return l, t, r - l, b - t


UIPI_HINT = (
    "Windows UIPI 权限隔离阻止了本 MCP 进程操控游戏窗口：游戏当前以【管理员权限】（或被反作弊保护为更高完整性级别）运行，"
    "而运行 MCP 的 AI 外壳是普通权限。解决方案：① 以【管理员身份运行】你的 AI 外壳后重新启用本 MCP（UI 自动导入即可正常工作）；"
    "或② 游戏不要以管理员身份运行。注意：只要 Lua 桥脚本在游戏内运行，mw_model_set / mw_model_attach / mw_lua_exec 等 Lua 指令不受影响。"
)


def python_is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def focus_window(hwnd: int) -> None:
    if not win32gui.IsWindow(hwnd):
        raise RuntimeError(f"窗口句柄 {hwnd} 不存在")
    try:
        if win32gui.IsIconic(hwnd) or win32gui.GetWindowRect(hwnd)[0] <= -10000:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            for _ in range(15):
                time.sleep(0.1)
                if not win32gui.IsIconic(hwnd) and win32gui.GetWindowRect(hwnd)[0] > -10000:
                    break
            else:
                _flags, _show, _minp, _maxp, rcNormal = win32gui.GetWindowPlacement(hwnd)
                nl, nt, nr, nb = rcNormal
                win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, nl, nt, nr - nl, nb - nt, 0x0040)
    except pywintypes.error as e:
        raise RuntimeError(f"{UIPI_HINT}（原始错误: {e}）")
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # 附加到前台线程输入队列以绕过 SetForegroundWindow 限制
        fg = user32.GetForegroundWindow()
        cur_tid = win32api.GetCurrentThreadId()
        fg_tid, _ = win32process.GetWindowThreadProcessId(fg)
        tgt_tid, _ = win32process.GetWindowThreadProcessId(hwnd)
        user32.AttachThreadInput(cur_tid, fg_tid, True)
        user32.AttachThreadInput(cur_tid, tgt_tid, True)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
    except pywintypes.error as e:
        raise RuntimeError(f"{UIPI_HINT}（原始错误: {e}）")
    if win32gui.IsIconic(hwnd) or win32gui.GetWindowRect(hwnd)[0] <= -10000:
        raise RuntimeError(f"游戏窗口当前处于最小化/离屏状态且无法从外部恢复。{UIPI_HINT}")
    time.sleep(0.2)


def get_client_geometry(hwnd: int) -> dict[str, Any]:
    """获取窗口客户区几何信息（全部为物理像素，原点为客户区左上角而非外框左上角）。"""
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    iconic = bool(win32gui.IsIconic(hwnd)) or l <= -10000
    _flags, _show, _minp, _maxp, rcNormal = win32gui.GetWindowPlacement(hwnd)
    rl, rt, rr, rb = rcNormal if iconic else (l, t, r, b)
    cr = win32gui.GetClientRect(hwnd)  # (left, top, right, bottom)
    cw, ch = int(cr[2] - cr[0]), int(cr[3] - cr[1])
    pt = win32gui.ClientToScreen(hwnd, (int(cr[0]), int(cr[1])))
    ox, oy = int(pt[0]), int(pt[1])
    dpi = 96
    try:
        dpi = int(user32.GetDpiForWindow(hwnd) or 96)
    except Exception:
        pass
    # 若宿主进程已固化为 DPI unaware，系统 API 返回逻辑像素，手动按缩放比换算为物理像素
    logical_fallback = False
    if not DPI_AWARE and dpi != 96 and cw > 0:
        ratio = dpi / 96.0
        # 逻辑客户区宽度通常恰好对应 rcNormal 宽扣掉边框
        if abs(cw - int(round((rr - rl) / ratio))) < 4:
            cw, ch = int(round(cw * ratio)), int(round(ch * ratio))
            ox, oy = int(round(ox * ratio)), int(round(oy * ratio))
            logical_fallback = True
    return {
        "hwnd": hwnd,
        "iconic": iconic,
        "client_origin_screen": [ox, oy],
        "client_size": [cw, ch],
        "window_rect_normal": [int(rl), int(rt), int(rr - rl), int(rb - rt)],
        "dpi": dpi,
        "dpi_scale": round(dpi / 96.0, 4),
        "process_dpi_aware": DPI_AWARE,
        "logical_virtualized_fallback": logical_fallback,
        "coord_space": "client_px",
    }


def screenshot_game(hwnd: int | None = None, save: bool = True, scope: str = "client") -> tuple[bytes, Path | None, dict[str, Any]]:
    """截取游戏客户区（默认）或整个外框。客户区截图上的像素坐标可直接传给 space='client_px' 点击。"""
    hwnd = find_game_window(hwnd=hwnd)
    focus_window(hwnd)
    geo = get_client_geometry(hwnd)
    if geo["iconic"] or geo["client_size"][0] <= 0 or geo["client_size"][1] <= 0:
        raise RuntimeError("游戏窗口当前处于最小化状态，无法截取有效画面。请先恢复游戏窗口，或使用 Lua 引擎内截图。")
    if scope == "window":
        l, t, w, h = get_window_rect(hwnd)
        space = "window_px"
    else:
        l, t = geo["client_origin_screen"]
        w, h = geo["client_size"]
        space = "client_px"
    img = ImageGrab.grab(bbox=(l, t, l + w, t + h), all_screens=True)
    p = None
    if save:
        d = RUNTIME_DIR / "screenshots"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"shot_{int(time.time() * 1000)}.png"
        img.save(p, format="PNG")
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    meta: dict[str, Any] = {
        "left": l, "top": t, "width": w, "height": h,
        "coord_space": space, "pixel_to_click": "space='client_px', normalized=False, 传截图上的像素坐标",
        "dpi": geo["dpi"], "dpi_scale": geo["dpi_scale"], "process_dpi_aware": DPI_AWARE,
    }
    return buf.getvalue(), p, meta


def _to_screen_xy(hwnd: int, x: float, y: float, normalized: bool, space: str = "client") -> tuple[int, int]:
    if space == "screen_px":
        return int(round(x)), int(round(y))
    geo = get_client_geometry(hwnd)
    if geo["iconic"] or geo["client_size"][0] <= 0:
        raise RuntimeError("游戏窗口处于最小化状态，不能执行坐标点击。请先恢复窗口，或使用 Lua 内 FGUI 点击（无需窗口恢复）。")
    if space == "window_px":
        l, t, w, h = get_window_rect(hwnd)
        return l + (int(x * w) if normalized else int(round(x))), t + (int(y * h) if normalized else int(round(y)))
    ox, oy = geo["client_origin_screen"]
    cw, ch = geo["client_size"]
    return ox + (int(round(x * cw)) if normalized else int(round(x))), oy + (int(round(y * ch)) if normalized else int(round(y)))


def _virtual_desktop_rect() -> tuple[int, int, int, int]:
    # SM_XVIRTUALSCREEN=76, SM_YVIRTUALSCREEN=77, SM_CXVIRTUALSCREEN=78, SM_CYVIRTUALSCREEN=79
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = user32.GetSystemMetrics(78) or 1
    vh = user32.GetSystemMetrics(79) or 1
    return vx, vy, vw, vh


def _send_mouse_button(button: str, is_down: bool) -> bool:
    flags_map = {
        "left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040),
    }
    flags = flags_map.get(button.lower(), flags_map["left"])[0 if is_down else 1]
    inp = INPUT()
    inp.type = 0  # INPUT_MOUSE
    inp.mi = MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=0)
    arr = (INPUT * 1)(inp)
    sent = user32.SendInput(1, ctypes.byref(arr), ctypes.sizeof(INPUT))
    return sent == 1


def _move_cursor_abs(sx: int, sy: int) -> str:
    vx, vy, vw, vh = _virtual_desktop_rect()
    nx = int(round((sx - vx) * 65535.0 / max(vw - 1, 1)))
    ny = int(round((sy - vy) * 65535.0 / max(vh - 1, 1)))
    inp = INPUT()
    inp.type = 0
    inp.mi = MOUSEINPUT(dx=nx, dy=ny, mouseData=0, dwFlags=0x8000 | 0x0001 | 0x4000, time=0, dwExtraInfo=0)  # ABSOLUTE|MOVE|VIRTUALDESK
    arr = (INPUT * 1)(inp)
    if user32.SendInput(1, ctypes.byref(arr), ctypes.sizeof(INPUT)) == 1:
        return "SendInput(ABSOLUTE|VIRTUALDESK)"
    win32api.SetCursorPos((int(sx), int(sy)))
    return "SetCursorPos(fallback)"


def click_at(hwnd: int | None = None, x: float = 0, y: float = 0, normalized: bool = True,
             button: str = "left", clicks: int = 1, focus: bool = True, space: str = "client_px") -> dict[str, Any]:
    """在客户区物理像素（默认）/外框像素/屏幕像素空间执行点击，并回读真实光标位置核验落点。"""
    hwnd = find_game_window(hwnd=hwnd)
    if focus:
        focus_window(hwnd)
    sx, sy = _to_screen_xy(hwnd, x, y, normalized, space)
    move_method = _move_cursor_abs(sx, sy)
    time.sleep(0.06)
    for _ in range(clicks):
        _send_mouse_button(button, True)
        time.sleep(0.035)
        _send_mouse_button(button, False)
        time.sleep(0.09)
    try:
        ax, ay = win32api.GetCursorPos()
    except Exception:
        ax, ay = sx, sy
    geo = get_client_geometry(hwnd)
    ox, oy = geo["client_origin_screen"]
    return {
        "target_screen_px": [sx, sy], "actual_cursor_screen_px": [ax, ay],
        "actual_client_px": [ax - ox, ay - oy], "offset_px": [ax - sx, ay - sy],
        "move_method": move_method, "coord_space": "client_px", "dpi_scale": geo["dpi_scale"],
        "button": button, "clicks": clicks,
    }


def press_key(key: str, hold_ctrl: bool = False, hold_alt: bool = False) -> None:
    k = key.upper()
    vk = VK_MAP.get(k, vk_or_none(key))
    if vk is None:
        raise ValueError(f"未知按键: {key}")
    if hold_ctrl:
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
    if hold_alt:
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
    try:
        win32api.keybd_event(vk, 0, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    finally:
        if hold_alt:
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        if hold_ctrl:
            win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def vk_or_none(s: str) -> int | None:
    try:
        return win32api.VkKeyScan(s) & 0xFF
    except Exception:
        return None


def hotkey(combo: str, hwnd: int | None = None) -> None:
    if hwnd:
        focus_window(hwnd)
    parts = [p.strip().upper() for p in combo.replace(" ", "").split("+") if p.strip()]
    ctrl = "CTRL" in parts
    alt = "ALT" in parts
    main = [p for p in parts if p not in ("CTRL", "ALT")]
    key = main[0] if main else "A"
    press_key(key, hold_ctrl=ctrl, hold_alt=alt)


def type_text(text: str, hwnd: int | None = None, press_enter: bool = False) -> None:
    if hwnd:
        focus_window(hwnd)
    set_clipboard_text(text)
    time.sleep(0.08)
    hotkey("ctrl+v", hwnd=hwnd)
    if press_enter:
        time.sleep(0.1)
        press_key("ENTER")


_SendMessageTimeoutW = user32.SendMessageTimeoutW
_SendMessageTimeoutW.restype = ctypes.c_ssize_t
_SendMessageTimeoutW.argtypes = [
    ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p,
    ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t),
]


def _send_text_message_timeout(hwnd: int, text: str) -> None:
    res = ctypes.c_size_t(0)
    buf = ctypes.create_unicode_buffer(text)
    ptr = ctypes.cast(buf, ctypes.c_void_p)
    ok = _SendMessageTimeoutW(hwnd, 0x000C, 0, ptr, 0x0002, 2000, ctypes.byref(res))  # WM_SETTEXT, SMTO_ABORTIFHUNG
    if not ok:
        raise RuntimeError("SendMessageTimeoutW(WM_SETTEXT) 超时或失败")


def _send_bmp_click_timeout(hwnd: int) -> None:
    res = ctypes.c_size_t(0)
    _SendMessageTimeoutW(hwnd, 0x00F5, 0, None, 0x0002, 3000, ctypes.byref(res))  # BM_CLICK


def _walk_children(hwnd: int) -> list[int]:
    out = []

    def cb(child, _):
        out.append(child)

    win32gui.EnumChildWindows(hwnd, cb, None)
    return out


def find_file_dialog(timeout: float = 15.0) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for w in list_windows():
            try:
                if win32gui.GetClassName(w["hwnd"]) == "#32770":
                    t = w["title"]
                    # 常见打开文件对话框标题
                    if any(k in t for k in ("打开", "Open", "选择", "导入")) or t == "":
                        return w["hwnd"]
            except Exception:
                continue
        time.sleep(0.2)
    return None


def fill_file_dialog(file_path: str, timeout: float = 20.0) -> dict[str, Any]:
    """Locate standard Windows Open dialog, fill filename and press Open (IDOK)."""
    abs_path = str(Path(file_path).resolve())
    if not Path(abs_path).exists():
        raise FileNotFoundError(abs_path)
    dlg = find_file_dialog(timeout=timeout)
    if not dlg:
        raise TimeoutError(f"在 {timeout}s 内未检测到系统文件打开对话框")

    set_clipboard_text(abs_path)
    time.sleep(0.15)
    edit_hwnd = None
    for ch in _walk_children(dlg):
        cls = win32gui.GetClassName(ch)
        cid = win32gui.GetDlgCtrlID(ch)
        if cls == "Edit" and (cid == 0x047C or edit_hwnd is None):
            edit_hwnd = ch
            if cid == 0x047C:
                break

    method = ""
    if edit_hwnd:
        try:
            _send_text_message_timeout(edit_hwnd, abs_path)
            method = "WM_SETTEXT"
        except Exception:
            pass

    if not method:
        # 键盘兜底：Alt+N 定位文件名输入框 -> 全选 -> 粘贴
        try:
            focus_window(dlg)
            hotkey("alt+n")
            time.sleep(0.1)
            hotkey("ctrl+a")
            hotkey("ctrl+v")
            method = "keyboard_alt_n"
        except Exception as e:
            raise RuntimeError(f"文件对话框填写失败: {e}")

    time.sleep(0.25)
    ok_btn = win32gui.GetDlgItem(dlg, 1)
    if ok_btn:
        _send_bmp_click_timeout(ok_btn)
        method += "+BM_CLICK"
    else:
        press_key("ENTER")
        method += "+ENTER"
    return {"dialog_hwnd": dlg, "file": abs_path, "method": method}
