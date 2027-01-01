"""Adaptive UI (FGUI) fallback channel tests: gating, semantic steps, file-dialog tolerance."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from minworld_mcp import ui_fallback as uf
from minworld_mcp import winops


class _Bridge:
    def __init__(self, act=None):
        self.queries = []
        self.act = act or {"success": True}

    def call(self, op, params, timeout=15):
        if op == "ui_find":
            self.queries.append(params)
            return {"success": True, "matches": [{"path": "groot/0/6/15/1/1", "ref": "u1"}]}
        if op == "ui_act":
            return self.act
        return {"success": False}


def test_v4_profile_calibrated_steps():
    prof = json.loads(Path("minworld_mcp/resources/resource_import.default.json").read_text(encoding="utf-8"))
    assert prof["version"] == 4
    steps = prof["before_file_dialog"]
    assert [s["name"] for s in steps] == [
        "open_resource_center", "switch_cloud_tab", "click_add_model", "click_import_local",
    ]
    assert steps[0]["fgui_name"] == "btn_reslib"
    assert steps[1]["text"] == "云资源" and steps[1]["fgui_cls"] == "miniui.GButton"
    assert steps[2]["fgui_name"] == "n2" and steps[2]["text"] == "新增"
    assert steps[3]["text"] == "导入本地资源"
    # v4：文件框选定模型后，游戏异步转换并弹出「导入设置」面板，必须点面板的「确定」才创建资源
    after = prof["after_file_dialog"]
    assert [s["name"] for s in after] == ["wait_import_settings_panel", "confirm_import_settings"]
    assert after[0]["action"] == "fgui_wait" and after[0]["fgui_path"] == "groot/3/1/4"
    assert after[1]["action"] == "fgui_click" and after[1]["fgui_path"] == "groot/3/1/4" and after[1]["text"] == "确定"


def test_semantic_steps_pass_precise_selectors(monkeypatch):
    monkeypatch.setattr(uf.time, "sleep", lambda _: None)
    br = _Bridge()
    steps = [{
        "name": "open_resource_center", "action": "fgui_click",
        "fgui_name": "btn_reslib", "fgui_cls": "miniui.GButton",
        "fgui_path": "groot/0/6/15/1/1", "fgui_root": "groot", "wait_sec": 0,
    }]
    log = uf.run_semantic_steps(br, steps, hwnd=1)
    assert log[0]["ok"] is True
    assert br.queries[0] == {
        "name": "btn_reslib", "cls": "miniui.GButton",
        "path": "groot/0/6/15/1/1", "root": "groot", "limit": 50,
    }


def test_click_selector_tolerates_modal_file_dialog_timeout(monkeypatch):
    br = _Bridge(act={"success": False, "stage": "timeout"})
    monkeypatch.setattr(winops, "find_file_dialog", lambda timeout=15.0, pid=None: 4242)
    r = uf.click_selector(br, {"text": "导入本地资源"})
    assert r["ok"] is True and r["file_dialog_open"] is True


def test_click_selector_still_fails_when_no_dialog(monkeypatch):
    br = _Bridge(act={"success": False, "stage": "timeout"})
    monkeypatch.setattr(winops, "find_file_dialog", lambda timeout=15.0, pid=None: None)
    r = uf.click_selector(br, {"text": "导入本地资源"})
    assert r["ok"] is False and r["file_dialog_open"] is False


def test_find_file_dialog_recognizes_choose_file_and_prefers_pid(monkeypatch):
    monkeypatch.setattr(winops, "list_windows", lambda: [
        {"hwnd": 11, "title": "choose file", "class": "#32770", "pid": 999},
        {"hwnd": 22, "title": "choose file", "class": "#32770", "pid": 31484},
        {"hwnd": 33, "title": "计算器", "class": "#32770", "pid": 31484},
    ])
    assert winops.find_file_dialog(timeout=0.1, pid=31484) == 22
    assert winops.find_file_dialog(timeout=0.1) == 11


# ---------------------------------------------------------------- gating

def test_fallback_gate_requires_confirm_and_reason():
    br = _Bridge()
    r = uf.execute_fallback_steps(br, [{"action": "fgui_click", "text": "确定"}], reason="api down", confirm=False)
    assert r["ok"] is False and r["error_code"] == "UI_FALLBACK_NOT_CONFIRMED"
    r2 = uf.execute_fallback_steps(br, [], reason="", confirm=True)
    assert r2["ok"] is False and r2["error_code"] == "REASON_REQUIRED"
    # 门控拒绝必须发生在任何桥流量之前
    assert not br.queries


def test_fallback_kill_switch(monkeypatch):
    monkeypatch.setenv("MW_UI_FALLBACK", "0")
    br = _Bridge()
    r = uf.execute_fallback_steps(br, [{"action": "fgui_click", "text": "x"}], reason="r", confirm=True)
    assert r["ok"] is False and r["error_code"] == "UI_FALLBACK_DISABLED"
    assert not br.queries


# ---------------------------------------------------------------- adaptive

def test_adaptive_prefers_api_without_gating():
    r = uf.adaptive(lambda: {"ok": True, "v": 1}, [{"action": "fgui_click", "text": "x"}],
                    reason="unused", confirm=False, max_wait_s=2.0)
    assert r["via"] == "api" and r["ok"] is True and r["result"]["v"] == 1


def test_adaptive_falls_back_on_timeout(monkeypatch):
    monkeypatch.setattr(uf.time, "sleep", lambda _: None)
    stall = threading.Event()

    def slow_api():
        stall.wait(0.8)  # Event.wait is NOT patched; thread outlives max_wait_s
        return {"ok": True}

    r = uf.adaptive(slow_api, [{"action": "fgui_click", "text": "确定"}],
                    reason="api stalled", confirm=True, max_wait_s=0.15, bridge=_Bridge())
    assert r["via"] == "ui_fallback"
    assert r["fallback_reason"].startswith("api timeout")
    assert r["ok"] is True and r["reason"] == "api stalled"


def test_adaptive_falls_back_on_api_failure():
    def bad_api():
        return {"ok": False, "error": "NATIVE_BRIDGE_UNAVAILABLE"}

    r = uf.adaptive(bad_api, [{"action": "fgui_click", "text": "确定"}],
                    reason="api down", confirm=True, max_wait_s=2.0, bridge=_Bridge())
    assert r["via"] == "ui_fallback" and r["ok"] is True
    assert "api returned failure" in r["fallback_reason"] or "NATIVE_BRIDGE_UNAVAILABLE" in r["fallback_reason"]


def test_adaptive_gate_blocks_fallback_but_api_result_kept(monkeypatch):
    monkeypatch.setattr(uf.time, "sleep", lambda _: None)
    r = uf.adaptive(lambda: {"ok": False}, [{"action": "fgui_click", "text": "x"}],
                    reason="api down", confirm=False, max_wait_s=1.0, bridge=_Bridge())
    assert r["via"] == "adaptive" and r["ok"] is False
    assert r["error_code"] == "UI_FALLBACK_NOT_CONFIRMED"
    assert r["fallback_reason"] == "api returned failure"
