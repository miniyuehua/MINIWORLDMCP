"""T3 深层原生门控（deep_ops）与 mw_brief 决策证据包（brief）测试。"""
from __future__ import annotations

import json

import pytest

from minworld_mcp import brief, deep_ops


# ---------------------------------------------------------------- deep gating

def test_gate_requires_confirm():
    g = deep_ops.check_deep_gate(confirm=False, reason="有原因")
    assert g is not None and g["error_code"] == "DEEP_NATIVE_NOT_CONFIRMED"


def test_gate_requires_reason():
    g = deep_ops.check_deep_gate(confirm=True, reason="")
    assert g is not None and g["error_code"] == "REASON_REQUIRED"


def test_gate_kill_switch(monkeypatch):
    monkeypatch.setenv("MW_DEEP_NATIVE", "0")
    g = deep_ops.check_deep_gate(confirm=True, reason="有原因")
    assert g is not None and g["error_code"] == "DEEP_NATIVE_DISABLED"
    assert deep_ops.deep_enabled() is False


def test_gate_passes_when_all_conditions_met(monkeypatch):
    monkeypatch.setenv("MW_DEEP_NATIVE", "1")
    assert deep_ops.check_deep_gate(confirm=True, reason="引用 mw_brief 证据") is None


# ---------------------------------------------------------------- deep_callv

def test_deep_callv_prefers_slot_form(monkeypatch):
    calls = {}

    def fake_slot(obj, name, slot, **kw):
        calls["slot"] = (obj, name, slot)
        return {"ok": True, "rax": "0x1"}

    def fake_func(*a, **kw):  # must not be called
        calls["func"] = True
        return {"ok": True}

    monkeypatch.setattr(deep_ops.native_bridge, "callv_slot", fake_slot)
    monkeypatch.setattr(deep_ops.native_bridge, "callv", fake_func)
    res = deep_ops.deep_callv("0xAA", name="World", slot=25, arg1=1)
    assert res["ok"] is True and res["tier"] == "T3" and res["form"] == "slot"
    assert calls["slot"] == ("0xAA", "World", 25) and "func" not in calls


def test_deep_callv_func_form_requires_func():
    res = deep_ops.deep_callv("0xAA")  # neither slot nor func
    assert res["ok"] is False and res["error_code"] == "FUNC_OR_SLOT_REQUIRED"


def test_deep_callv_func_form(monkeypatch):
    monkeypatch.setattr(deep_ops.native_bridge, "callv",
                        lambda obj, func, **kw: {"ok": True, "rax": "0x0", "func": func})
    res = deep_ops.deep_callv("0xAA", func="0x2e4cf70")
    assert res["ok"] is True and res["form"] == "func" and res["tier"] == "T3"


# ---------------------------------------------------------------- deep_probe

def test_deep_probe_kind_routing(monkeypatch):
    seen = {}
    monkeypatch.setattr(deep_ops.native_bridge, "probe",
                        lambda addr, read=64, timeout=30.0: (seen.setdefault("probe", addr), {"ok": True})[1])
    monkeypatch.setattr(deep_ops.native_bridge, "objects",
                        lambda name, read_bytes=64, max_results=20, scan_mb=4096, timeout=90.0:
                        (seen.setdefault("objects", name), {"ok": True})[1])
    monkeypatch.setattr(deep_ops.native_bridge, "logs",
                        lambda since=0, limit=100, level="", event="", timeout=4.0:
                        (seen.setdefault("logs", since), {"ok": True})[1])
    assert deep_ops.deep_probe("probe", addr="0x10")["kind"] == "probe"
    assert deep_ops.deep_probe("objects", rtti_name="World")["kind"] == "objects"
    assert deep_ops.deep_probe("logs")["kind"] == "logs"
    assert seen == {"probe": "0x10", "objects": "World", "logs": 0}


def test_deep_probe_param_validation():
    assert deep_ops.deep_probe("probe")["error_code"] == "ADDR_REQUIRED"
    assert deep_ops.deep_probe("objects")["error_code"] == "RTTI_NAME_REQUIRED"
    assert deep_ops.deep_probe("bad_kind")["error_code"] == "KIND_UNSUPPORTED"


# ---------------------------------------------------------------- brief

def test_brief_sections_are_fault_tolerant(monkeypatch):
    def boom():
        raise RuntimeError("offline")

    monkeypatch.setattr(brief, "_bridge", boom)
    monkeypatch.setattr(brief, "_game", boom)
    monkeypatch.setattr(brief, "_route_c", boom)
    out = brief.build_brief()
    assert out["ok"] is True
    assert out["bridge"]["unavailable"] and "RuntimeError" in out["bridge"]["error"]
    assert out["tiers"]["upgrade_rule"].startswith("逐级升级")
    assert out["next"]


def test_brief_route_c_shape():
    out = brief.build_brief()
    rc = out["route_c"]
    assert "open_count" in rc and "evidence_count" in rc
    for o in rc["open_obligations"]:
        assert set(o.keys()) == {"id", "subject"}


def test_brief_skills_index_loaded():
    out = brief.build_brief()
    sk = out["skills"]
    if sk.get("count"):
        assert sk["skills"][0]["tier"] and sk["skills"][0]["path"].startswith("docs/skills/")


# ---------------------------------------------------------------- routing self-check

def test_routing_metrics_and_distribution(monkeypatch):
    import json as _json
    lines = "\n".join(
        _json.dumps({"ts": 1, "tool": t, "ok": True})
        for t in ["mw_lua_exec"] * 18 + ["mw_ping", "mw_brief"]
    ) + "\n"
    from pathlib import Path
    import tempfile
    tmp = Path(tempfile.mkdtemp()) / "audit.jsonl"
    tmp.write_text(lines, encoding="utf-8")
    monkeypatch.setattr(brief, "AUDIT_PATH", tmp)
    r = brief._routing()
    assert r["metrics"]["batch_vs_single_speedup"] == "334x（决定变量是往返次数，不是执行层语言）"
    assert r["longest_same_tool_run"] == 18
    assert r["collapse_warnings"] and "连续调用" in r["collapse_warnings"][0]
    assert r["tool_distribution"]["mw_lua_exec"] == 18


def test_routing_lua_without_batch_warning(monkeypatch):
    import json as _json, tempfile
    from pathlib import Path
    lines = "\n".join(_json.dumps({"ts": 1, "tool": "mw_lua_exec", "ok": True}) for _ in range(12)) + "\n"
    tmp = Path(tempfile.mkdtemp()) / "audit.jsonl"
    tmp.write_text(lines, encoding="utf-8")
    monkeypatch.setattr(brief, "AUDIT_PATH", tmp)
    r = brief._routing()
    assert any("无 batch/session" in w for w in r["collapse_warnings"])


def test_routing_quiet_when_healthy(monkeypatch):
    import json as _json, tempfile
    from pathlib import Path
    tools = ["mw_brief", "mw_ping", "mw_native_batch"] * 4
    lines = "\n".join(_json.dumps({"ts": 1, "tool": t, "ok": True}) for t in tools) + "\n"
    tmp = Path(tempfile.mkdtemp()) / "audit.jsonl"
    tmp.write_text(lines, encoding="utf-8")
    monkeypatch.setattr(brief, "AUDIT_PATH", tmp)
    r = brief._routing()
    assert r["collapse_warnings"] == [] and r["longest_same_tool_run"] == 1


def test_brief_includes_routing_section():
    out = brief.build_brief()
    assert "routing" in out and out["routing"]["table"].endswith("#路由表")
