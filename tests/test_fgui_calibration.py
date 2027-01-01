"""FGUI import-path calibration (v3 profile) and modal file-dialog tolerance tests."""
from __future__ import annotations

import json
from pathlib import Path

from minworld_mcp import fgui_client, importer, winops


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


def test_v3_profile_calibrated_steps():
    prof = json.loads(Path("minworld_mcp/resources/resource_import.default.json").read_text(encoding="utf-8"))
    assert prof["version"] == 3
    steps = prof["before_file_dialog"]
    assert [s["name"] for s in steps] == [
        "open_resource_center", "switch_cloud_tab", "click_add_model", "click_import_local",
    ]
    assert steps[0]["fgui_name"] == "btn_reslib"
    assert steps[1]["text"] == "云资源" and steps[1]["fgui_cls"] == "miniui.GButton"
    assert steps[2]["fgui_name"] == "n2" and steps[2]["text"] == "新增"
    assert steps[3]["text"] == "导入本地资源"
    assert prof["after_file_dialog"] == []


def test_semantic_steps_pass_precise_selectors(monkeypatch):
    monkeypatch.setattr(fgui_client.time, "sleep", lambda _: None)
    br = _Bridge()
    steps = [{
        "name": "open_resource_center", "action": "fgui_click",
        "fgui_name": "btn_reslib", "fgui_cls": "miniui.GButton",
        "fgui_path": "groot/0/6/15/1/1", "fgui_root": "groot", "wait_sec": 0,
    }]
    log = fgui_client.run_semantic_steps(br, steps, hwnd=1)
    assert log[0]["ok"] is True
    assert br.queries[0] == {
        "name": "btn_reslib", "cls": "miniui.GButton",
        "path": "groot/0/6/15/1/1", "root": "groot", "limit": 50,
    }


def test_click_selector_tolerates_modal_file_dialog_timeout(monkeypatch):
    br = _Bridge(act={"success": False, "stage": "timeout"})
    monkeypatch.setattr(winops, "find_file_dialog", lambda timeout=15.0, pid=None: 4242)
    r = fgui_client.click_selector(br, {"text": "导入本地资源"})
    assert r["ok"] is True and r["file_dialog_open"] is True


def test_click_selector_still_fails_when_no_dialog(monkeypatch):
    br = _Bridge(act={"success": False, "stage": "timeout"})
    monkeypatch.setattr(winops, "find_file_dialog", lambda timeout=15.0, pid=None: None)
    r = fgui_client.click_selector(br, {"text": "导入本地资源"})
    assert r["ok"] is False and r["file_dialog_open"] is False


def test_find_file_dialog_recognizes_choose_file_and_prefers_pid(monkeypatch):
    monkeypatch.setattr(winops, "list_windows", lambda: [
        {"hwnd": 11, "title": "choose file", "class": "#32770", "pid": 999},
        {"hwnd": 22, "title": "choose file", "class": "#32770", "pid": 31484},
        {"hwnd": 33, "title": "计算器", "class": "#32770", "pid": 31484},
    ])
    assert winops.find_file_dialog(timeout=0.1, pid=31484) == 22
    assert winops.find_file_dialog(timeout=0.1) == 11


def test_import_profile_loads_v3():
    prof = importer.load_profile()
    assert prof["version"] == 3
    assert prof["before_file_dialog"][0]["fgui_name"] == "btn_reslib"
