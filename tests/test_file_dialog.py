"""Test automatic filename fill + OK click against a real Windows GetOpenFileNameW dialog."""
from __future__ import annotations

import ctypes
import tempfile
import threading
from ctypes import wintypes
from pathlib import Path

from minworld_mcp import winops


class OPENFILENAMEW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND), ("hInstance", wintypes.HINSTANCE),
        ("lpstrFilter", wintypes.LPCWSTR), ("lpstrCustomFilter", wintypes.LPWSTR),
        ("nMaxCustFilter", wintypes.DWORD), ("nFilterIndex", wintypes.DWORD),
        ("lpstrFile", wintypes.LPWSTR), ("nMaxFile", wintypes.DWORD),
        ("lpstrFileTitle", wintypes.LPWSTR), ("nMaxFileTitle", wintypes.DWORD),
        ("lpstrInitialDir", wintypes.LPCWSTR), ("lpstrTitle", wintypes.LPCWSTR),
        ("Flags", wintypes.DWORD), ("nFileOffset", wintypes.WORD), ("nFileExtension", wintypes.WORD),
        ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", ctypes.c_void_p), ("lpfnHook", ctypes.c_void_p),
        ("lpTemplateName", wintypes.LPCWSTR), ("pvReserved", ctypes.c_void_p),
        ("dwReserved", wintypes.DWORD), ("FlagsEx", wintypes.DWORD),
    ]


def test_fill_real_windows_open_dialog():
    tmp = Path(tempfile.mkdtemp(prefix="dlg_test_"))
    target = tmp / "model_pack.zip"
    target.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    selected = []

    def show_dialog():
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        buf = ctypes.create_unicode_buffer(1024)
        ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
        ofn.nMaxFile = 1024
        ofn.lpstrTitle = "打开"
        ofn.lpstrFilter = "Zip Files (*.zip)\0*.zip\0All Files\0*.*\0"
        ofn.Flags = 0x00080000 | 0x00001000
        if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            selected.append(buf.value)

    t = threading.Thread(target=show_dialog, daemon=True)
    t.start()
    info = winops.fill_file_dialog(str(target), timeout=10)
    t.join(timeout=5)
    assert selected, f"Dialog did not close with selection: {info}"
    assert Path(selected[0]) == target
