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


def screenshot_game(hwnd: int | None = None, save: bool = True) -> tuple[bytes, Path | None, dict[str, int]]:
    hwnd = find_game_window(hwnd=hwnd)
    focus_window(hwnd)
    l, t, w, h = get_window_rect(hwnd)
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
    return buf.getvalue(), p, {"left": l, "top": t, "width": w, "height": h}


def _to_screen_xy(hwnd: int, x: float, y: float, normalized: bool) -> tuple[int, int]:
    l, t, w, h = get_window_rect(hwnd)
    px = int(x * w) if normalized else int(x)
    py = int(y * h) if normalized else int(y)
    return l + px, t + py


def click_at(hwnd: int | None = None, x: float = 0, y: float = 0, normalized: bool = True,
             button: str = "left", clicks: int = 1, focus: bool = True) -> dict[str, Any]:
    hwnd = find_game_window(hwnd=hwnd)
    if focus:
        focus_window(hwnd)
    sx, sy = _to_screen_xy(hwnd, x, y, normalized)
    win32api.SetCursorPos((sx, sy))
    time.sleep(0.05)
    down, up = {
        "left": (win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP),
        "right": (win32con.MOUSEEVENTF_RIGHTDOWN, win32con.MOUSEEVENTF_RIGHTUP),
        "middle": (win32con.MOUSEEVENTF_MIDDLEDOWN, win32con.MOUSEEVENTF_MIDDLEUP),
    }.get(button.lower(), (win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP))
    for _ in range(clicks):
        win32api.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        win32api.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.08)
    return {"clicked_screen_xy": [sx, sy], "button": button, "clicks": clicks}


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
