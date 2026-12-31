"""Run one-shot Lua code inside the open MiniWorld map and read the result back.

Path (no file bridge needed — the sandbox has no file IO):

  1. ``OfficialMCPClient.call_tool('create_script_component', ...)`` replaces
     the code of the fixed runner component (``uiid=mw_mcp_runner``). The game
     restarts that component, so ``Script:OnStart`` runs immediately.
  2. The runner executes the user chunk inside ``pcall(function() ... end)``,
     encodes ``"OK\\t"..tostring(result)`` (or ``"ERR\\t"..err``) and prints it
     through ``Chat:SendSystemMsg`` as short self-checked chunks.
  3. This module screenshots the game window, OCRs the chat column and decodes
     the chunks back into text.

Limits: at most 5 chunks (chat column shows ~6 lines) = 20 wire bytes
(salt + declared length + 3-byte ``OK\\t`` prefix + payload), so the returned
text is capped at ~16 ASCII characters; the declared-length header makes any
truncation or missing chunk fail loudly instead of returning an empty string.
Screenshots are taken at 1280×720 or the same aspect (the chat crop scales
with the client area). Retries re-run the script; the run letter and salt
byte change so OCR/filters get a fresh payload.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from . import lua_eval as LE

RUNNER_UIID = "mw_mcp_runner"
RUNNER_NAME = "MiniWorldMCP_Runner"

# Chat column as fractions of the client area (measured at 1280x720).
_REGION_RATIO = (860 / 1280, 100 / 720, 1280 / 1280, 430 / 720)

_OCR = None


def _get_ocr():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


def _chat_region(size: Tuple[int, int]) -> Tuple[int, int, int, int]:
    w, h = size
    r = _REGION_RATIO
    return (int(w * r[0]), int(h * r[1]), int(w * r[2]), int(h * r[3]))


def ocr_chat_lines(image_path: str) -> List[str]:
    """OCR the chat column of a 1280×720 (or same-aspect) screenshot."""
    import numpy as np
    from PIL import Image

    im = Image.open(image_path).convert("RGB")
    crop = im.crop(_chat_region(im.size))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    res, _ = _get_ocr()(np.array(crop))
    return [r[1] for r in (res or [])]


def _submit(om, script: str) -> Dict[str, Any]:
    return om.call_tool("create_script_component", {
        "name": RUNNER_NAME,
        "display_name": RUNNER_NAME,
        "uiid": RUNNER_UIID,
        "component_scope": "world",
        "attach_to_world": True,
        "run_in_editor": True,
        "run_env": "run_and_edit",
        "open_editor": False,
        "code": script,
    })


def _visible_runs(hwnd) -> set:
    """Run letters currently visible on screen (to avoid reusing them)."""
    try:
        from . import winops
        _png, path, _meta = winops.screenshot_game(hwnd)
        runs, _others = LE.parse_r_messages(ocr_chat_lines(path))
        return set(runs.keys())
    except Exception:
        return set()


def run_lua(code: str, wait: float = 4.0, retries: int = 3,
            timeout: float = 20.0) -> Dict[str, Any]:
    """Execute ``code`` in the running map and return its result.

    The code runs inside ``pcall(function() <code> end)``; use ``return ...``
    to produce a value. Returns a JSON-friendly dict:
    ``{ok, result, error?, attempts, elapsed_ms, lines}``.

    The runner polls screenshots for up to ``wait`` seconds after each submit
    because chat messages take a moment to render and stay ~10 s.
    """
    import random
    from . import launcher, winops
    from .official_mcp import OfficialMCPClient

    t0 = time.monotonic()
    ok, err = LE.validate_lua(code)
    if not ok:
        return {"ok": False, "error": "LUA_SYNTAX", "message": err, "attempts": 0,
                "elapsed_ms": 0, "lines": []}

    hwnd = launcher.find_game_window_safe()
    if not hwnd:
        return {"ok": False, "error": "GAME_WINDOW_NOT_FOUND", "attempts": 0,
                "elapsed_ms": 0, "lines": []}

    om = OfficialMCPClient(timeout=20)
    taken = _visible_runs(hwnd)
    last_lines: List[str] = []
    attempt_log: List[Dict[str, Any]] = []
    for attempt in range(1, max(1, retries) + 1):
        if time.monotonic() - t0 > timeout:
            break
        pool = [c for c in "abcdefghijklmnopqrstuvwxyz" if c not in taken] or list("abcdefghijklmnopqrstuvwxyz")
        run = random.choice(pool)
        taken.add(run)
        res = _submit(om, LE.build_script(code, run))
        if res.get("_is_error"):
            return {"ok": False, "error": "OFFICIAL_MCP_ERROR",
                    "message": str(res.get("message") or res)[:300],
                    "attempts": attempt, "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "lines": last_lines}
        deadline = min(t0 + timeout, time.monotonic() + wait)
        while time.monotonic() < deadline:
            time.sleep(0.45)
            try:
                _png, path, _meta = winops.screenshot_game(hwnd)
                lines = ocr_chat_lines(path)
            except Exception as exc:  # OCR failure shouldn't kill the call
                attempt_log.append({"attempt": attempt, "ocr_error": str(exc)})
                continue
            last_lines = lines
            runs, _others = LE.parse_r_messages(lines)
            taken.update(runs.keys())
            if run not in runs:
                continue
            chunks = runs[run]
            transport_ok, (exec_ok, text) = LE.decode_detail(chunks)
            attempt_log.append({"attempt": attempt, "run": run, "chunks": chunks,
                                "transport_ok": transport_ok, "text": text})
            if transport_ok:
                out: Dict[str, Any] = {
                    "ok": exec_ok, "result": text,
                    "attempts": attempt,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "lines": lines,
                    "log": attempt_log,
                }
                if not exec_ok:
                    out["error"] = "LUA_ERROR"
                return out
    return {"ok": False, "error": "READBACK_FAILED", "attempts": len(attempt_log),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "lines": last_lines, "log": attempt_log}
