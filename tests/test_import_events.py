"""Event-driven model import tests (replaces fixed sleeps + full-tree rglob)."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from minworld_mcp import importer, import_events, model_tools


class FakeWatcher:
    def __init__(self, backend="win32", batches=None):
        self.backend = backend
        self._batches = list(batches or [])
        self.drained = []

    def drain(self):
        self.drained.append(len(self._batches))
        return self._batches.pop(0) if self._batches else []

    def start(self):
        return self


class FakeClock:
    """Deterministic monotonic clock: first call returns 0, then +step_ms per call."""
    def __init__(self, step_ms: float = 5.0):
        self.now = 0.0
        self.step_ms = step_ms
        self._first = True

    def __call__(self):
        if self._first:
            self._first = False
            return 0.0
        v = self.now
        self.now += self.step_ms / 1000.0
        return v


def _ev(name, action="created"):
    return import_events.ImportEvent(time.time(), action, "/tmp/" + name, name)


def test_is_relevant_event_filters_noise():
    assert import_events.is_relevant_event(_ev("r2_123456789.mf"))
    assert import_events.is_relevant_event(_ev("UGCObj_987.json"))
    assert import_events.is_relevant_event(_ev("model.data"))
    assert not import_events.is_relevant_event(_ev("debug.log"))
    assert not import_events.is_relevant_event(_ev("thumbnail.tmp"))


def test_wait_first_event_returns_immediately_on_event():
    clock = FakeClock(5.0)
    w = FakeWatcher(batches=[[], [_ev("debug.log"), _ev("r2_9001.mf")]])
    r = import_events.wait_first_event(w, timeout_ms=5000, clock=clock, sleep_fn=lambda _: None)
    assert r["triggered"] is True and r["backend"] == "win32"
    assert r["first_event_ms"] == pytest.approx(5.0)
    assert r["event_count"] == 1


def test_wait_first_event_timeout():
    clock = FakeClock(10.0)
    w = FakeWatcher(batches=[[], [], []])
    r = import_events.wait_first_event(w, timeout_ms=20, clock=clock, sleep_fn=lambda _: None)
    assert r["triggered"] is False and r["elapsed_ms"] == pytest.approx(20.0)


def test_wait_for_import_quiet_and_changed_files(tmp_path):
    f = tmp_path / "UGCObj_12345.mf"
    f.write_text("payload", encoding="utf-8")
    meta = (f.stat().st_mtime, f.stat().st_size)
    snap_calls = []

    def snap():
        snap_calls.append(1)
        return {str(f): meta}

    # 每 100ms 一次迭代：0 无事件 / 100 首事件 / 200 尾事件 / 300,400,500,600 静默达 400ms
    clock = FakeClock(100.0)
    w = FakeWatcher(batches=[[], [_ev("UGCObj_12345.mf")], [_ev("UGCObj_12345.mf", "modified")], [], [], [], []])
    r = import_events.wait_for_import(
        {}, w, timeout_ms=2000, quiet_ms=400, clock=clock, snap_fn=snap, sleep_fn=lambda _: None,
    )
    assert r["triggered"] is True
    assert r["first_event_ms"] == pytest.approx(100.0)
    assert r["event_count"] == 2
    assert r["changed_files"] == [str(f)]
    assert r["snapshot_ms"] is not None
    assert r["after_snap"] == {str(f): meta}
    assert len(snap_calls) == 1  # 只做一次快照


def test_wait_for_import_timeout_still_returns_changed_files(tmp_path):
    f = tmp_path / "r2_777.mf"
    f.write_text("x", encoding="utf-8")
    meta = (f.stat().st_mtime, f.stat().st_size)
    clock = FakeClock(600.0)
    w = FakeWatcher(batches=[[], []])
    r = import_events.wait_for_import(
        {}, w, timeout_ms=1200, quiet_ms=400, clock=clock,
        snap_fn=lambda: {str(f): meta}, sleep_fn=lambda _: None,
    )
    assert r["triggered"] is False and r["changed_files"] == [str(f)]


def test_finish_ui_import_event_driven_no_fixed_sleep(tmp_path, monkeypatch):
    """事件驱动路径：不调用固定 sleep，复用 after_snap，候选 ID 确定性提取。"""
    f = tmp_path / "r2_1798784486_888888888888.mf"
    f.write_text("UGCObj_888888888888", encoding="utf-8")
    meta = (f.stat().st_mtime, f.stat().st_size)
    after_snap = {str(f): meta}

    w = FakeWatcher(backend="win32", batches=[[], [_ev(f.name)], []])
    monkeypatch.setattr(import_events, "get_watcher", lambda: w)
    monkeypatch.setattr(importer.winops, "focus_window", lambda hwnd: None)
    monkeypatch.setattr(importer.winops, "fill_file_dialog", lambda p, timeout=25.0: {"ok": True})
    monkeypatch.setattr(importer.winops, "get_clipboard_text", lambda: "")
    monkeypatch.setattr(importer, "_run_steps", lambda *a, **kw: [])
    monkeypatch.setattr(importer.time, "sleep", lambda _: (_ for _ in ()).throw(AssertionError("fixed sleep called")))

    def fake_wait_for_import(before_snap, watcher, **kw):
        return {"triggered": True, "backend": "win32", "first_event_ms": 12.0,
                "elapsed_ms": 412.0, "event_count": 1, "events": [],
                "changed_files": [str(f)], "after_snap": after_snap, "snapshot_ms": 1.2}

    monkeypatch.setattr(import_events, "wait_for_import", fake_wait_for_import)
    # 确保 find_new_model_candidates 复用 after_snap 而不重新全盘扫描
    monkeypatch.setattr(model_tools, "snapshot_model_files",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("extra full snapshot")))

    result = importer._finish_ui_import_steps(
        None, 1, "box_import.zip", {"stages": {}}, [], [], [], {}, steps_already_run=True,
    )
    assert result["ok"] is True and result["status"] == "import_triggered"
    assert result["stages"]["import_start_event"]["triggered"] is True
    assert result["stages"]["import_done_event"]["triggered"] is True
    assert "r2_1798784486_888888888888" in result["asset_id_candidates"]
    assert "UGCObj_888888888888" in result["model_str_candidates"]


def test_finish_ui_import_fallback_when_watcher_unavailable(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(import_events, "get_watcher", lambda: FakeWatcher(backend="unavailable"))
    monkeypatch.setattr(importer.winops, "focus_window", lambda hwnd: None)
    monkeypatch.setattr(importer.winops, "fill_file_dialog", lambda p, timeout=25.0: {"ok": True})
    monkeypatch.setattr(importer.winops, "get_clipboard_text", lambda: "")
    monkeypatch.setattr(importer, "_run_steps", lambda *a, **kw: [])
    monkeypatch.setattr(importer.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(model_tools, "snapshot_model_files", lambda *a, **kw: {})

    result = importer._finish_ui_import_steps(
        None, 1, "box_import.zip", {"stages": {}}, [], [], [], {}, steps_already_run=True,
    )
    assert result["ok"] is True
    assert result["stages"]["import_start_event"]["backend"] == "fallback_sleep"
    assert result["stages"]["import_done_event"]["backend"] == "fallback_sleep"
    assert sleeps == [1.5, 5.0]


def test_clipboard_r2_id_uses_model_strs(tmp_path, monkeypatch):
    """修复 r2_ 剪贴板 ID 分支中 mstrs 未定义的 bug。"""
    w = FakeWatcher(backend="win32", batches=[[], [], []])
    monkeypatch.setattr(import_events, "get_watcher", lambda: w)
    monkeypatch.setattr(import_events, "wait_first_event", lambda *a, **kw: {"triggered": True})
    monkeypatch.setattr(import_events, "wait_for_import", lambda *a, **kw: {
        "triggered": True, "after_snap": {}, "changed_files": []})
    monkeypatch.setattr(importer.winops, "focus_window", lambda hwnd: None)
    monkeypatch.setattr(importer.winops, "fill_file_dialog", lambda p, timeout=25.0: {"ok": True})
    clip = ["", "r2_1798784486_555666"]
    monkeypatch.setattr(importer.winops, "get_clipboard_text", lambda: clip[0])
    monkeypatch.setattr(importer.winops, "set_clipboard_text", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(importer, "_run_steps", lambda *a, **kw: clip.__setitem__(0, "r2_1798784486_555666") or [])
    monkeypatch.setattr(model_tools, "find_new_model_candidates", lambda *a, **kw: {
        "changed_files": [], "resource_ids": [], "model_str_candidates": []})

    result = importer._finish_ui_import_steps(
        None, 1, "box_import.zip", {"stages": {}}, [], [],
        [{"name": "copy_id", "action": "fgui_click", "text": "复制"}], {}, steps_already_run=True,
    )
    assert result["ok"] is True
    assert "r2_1798784486_555666" in result["asset_id_candidates"]
    assert "r2_1798784486_555666" in result["model_str_candidates"]
