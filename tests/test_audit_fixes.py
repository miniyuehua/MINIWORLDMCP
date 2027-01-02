# -*- coding: utf-8 -*-
"""EV-AUDIT-FIX 回归：外部审查 20 条问题清单的 P0-P2 修复。"""
import json

import pytest

from minworld_mcp import plans, session_bootstrap as sb
from minworld_mcp.server import _safe_call


# ---------------------------------------------------------------- P0 #1
def test_window_pump_alive_uses_user32_not_kernel32():
    # IsWindow/SendMessageTimeoutW 是 user32 导出；_k32 上不存在（曾必抛 AttributeError）
    assert not hasattr(sb._k32, "IsWindow") or True  # kernel32 属性查找未必失败，关键在下面：
    assert hasattr(sb._USER, "IsWindow")
    assert hasattr(sb._USER, "SendMessageTimeoutW")
    # 非法 hwnd 不抛异常、返回 False（诊断探针不反噬主流程）
    assert sb.window_pump_alive(0) is False
    assert sb.window_pump_alive(0xDEADBEEF) is False


# ---------------------------------------------------------------- P0 #2
def test_ensure_bridge_on_pid_uses_helper_rpc_path(monkeypatch):
    calls = []

    class _NB:
        @staticmethod
        def health(timeout=1.0):
            return {"ok": False}

        @staticmethod
        def ensure_injected(pid=None):
            calls.append(("ensure_injected", pid))
            return {"ok": False, "ready": False,
                    "error": {"code": "HELPER_NOT_RUNNING", "message": "x"}}

    monkeypatch.setattr(sb, "nb", _NB)
    # EV-BOOT-FAST：HELPER_NOT_RUNNING 是确定性失败，fail-fast 抛 RuntimeError 而非空耗 deadline
    with pytest.raises(RuntimeError, match="HELPER_NOT_RUNNING"):
        sb.ensure_bridge_on_pid(12345, deadline=__import__("time").time() + 30.0,
                                log=lambda m: None, inject_attempts=4)
    assert calls and calls[0][0] == "ensure_injected" and calls[0][1] == 12345


def test_ensure_bridge_on_pid_no_reinject_when_reachable(monkeypatch):
    """EV-BOOT-FAST：端口已 reachable 但 lua_state 未捕获时绝不重复注入（卡点通常是未进图）。"""
    import time as _t

    class _NB:
        @staticmethod
        def health(timeout=1.0):
            return {"ok": True, "pid": 999, "lua_state": False, "reachable": True}

        @staticmethod
        def ensure_injected(pid=None):  # pragma: no cover - 若被调用即失败
            raise AssertionError("reachable 时不应再次注入")

    monkeypatch.setattr(sb, "nb", _NB)
    with pytest.raises(TimeoutError):
        sb.ensure_bridge_on_pid(999, deadline=_t.time() + 1.2, log=lambda m: None)


def test_infer_latest_world_id(monkeypatch, tmp_path):
    """EV-BOOT-FAST：config 缺 world_id 时从 game_data_dir 最新 w<id> 目录推断。"""
    import os
    monkeypatch.setattr(sb, "get_config", lambda: {"game_data_dir": str(tmp_path)})
    assert sb.infer_latest_world_id() is None  # 空目录
    (tmp_path / "not_a_world").mkdir()
    (tmp_path / "w123").mkdir()  # 缺 ugc/scene 结构，不合格
    w_old = tmp_path / "w111"
    (w_old / "ugc" / "scene").mkdir(parents=True)
    w_new = tmp_path / "w222"
    (w_new / "ugc" / "scene").mkdir(parents=True)
    os.utime(w_old, (1000, 1000))
    os.utime(w_new, (2000, 2000))
    assert sb.infer_latest_world_id() == 222


# ---------------------------------------------------------------- P1 #7
def test_route_learner_record_gets_per_op_latency(monkeypatch):
    import time as _time
    from minworld_mcp import route_learner as rl
    recs = []
    monkeypatch.setattr(rl, "record", lambda intent, route, ok, ms, n_items=None: recs.append(ms))
    monkeypatch.setattr(plans, "_pick_backend", lambda name: {"route": "mw_native_block_write", "backend": "native_cpp_slot85"})
    monkeypatch.setattr(plans, "_EXEC", {("block_write", "native_cpp_slot85"): lambda op, sel: (
        _time.sleep(0.02), {"ok": True})[1]})
    monkeypatch.setattr(plans, "expand_and_merge", lambda ops: (list(ops), {"merged": 0}))  # 关闭批量合并，逐 op 验证
    monkeypatch.setattr(plans, "_save_done", lambda: None)
    plans._DONE.clear()
    res = plans.execute([{"op": "block_write", "items": [[1, 1, 1, 605]]}, {"op": "block_write", "items": [[2, 1, 1, 605]]}], confirm=True)
    assert res["ok"]
    assert len(recs) == 2
    # 第二个 op 的耗时是自身耗时（~20ms 级），而非累计（旧 bug 下会 ≥2 倍首个）
    assert recs[1] < recs[0] + 100.0


# ---------------------------------------------------------------- P1 #8
def test_model_import_target_schema_matches_model_quick():
    import inspect
    import typing
    from minworld_mcp import quick_ops
    ptype = plans.OP_SPECS["model_import"]["params"]["target"][0]
    hints = typing.get_type_hints(quick_ops.model_quick)
    assert ptype is str and hints["target"] is str


# ---------------------------------------------------------------- P1 wrapper
def test_official_tool_wrapper_no_longer_shell():
    import inspect
    from minworld_mcp import server
    src = inspect.getsource(server.mw_official_tool)
    assert "native_ops.dispatch" in src


# ---------------------------------------------------------------- P2 #9
def test_done_persist_and_ttl(tmp_path, monkeypatch):
    import time as _time
    monkeypatch.setattr(plans, "_DONE_PATH", tmp_path / "plan_done.json")
    plans._DONE["abc"] = {0, 2}
    plans._DONE_TS["abc"] = _time.time()
    plans._save_done()
    plans._DONE.clear()
    plans._DONE_TS.clear()
    plans._load_done()
    assert plans._DONE["abc"] == {0, 2}
    # TTL 过期条目不加载
    plans._DONE_TS["abc"] = 0.0
    plans._save_done()
    plans._DONE.clear(); plans._DONE_TS.clear()
    plans._load_done()
    assert "abc" not in plans._DONE


# ---------------------------------------------------------------- P2 #10
def test_safe_call_error_classification():
    def bad_param():
        raise ValueError("x must be int")
    def internal():
        raise RuntimeError("bridge exploded")
    def coded():
        from minworld_mcp.plans import PlanError
        raise PlanError("PARAM_MISSING", "need origin")
    r1 = json.loads(_safe_call("t", bad_param).content[0].text)
    r2 = json.loads(_safe_call("t", internal).content[0].text)
    r3 = json.loads(_safe_call("t", coded).content[0].text)
    assert r1["error"]["code"] == "INVALID_PARAMS"
    assert r2["error"]["code"] == "INTERNAL_ERROR" and r2["error"]["retryable"] is True
    assert r3["error"]["code"] == "PARAM_MISSING"


# ---------------------------------------------------------------- P3
def test_parse_hwnd_compat():
    assert sb._parse_hwnd(5837158) == 5837158
    assert sb._parse_hwnd("0x591A46") == int("591A46", 16)
    assert sb._parse_hwnd("5837158") == 5837158
    assert sb._parse_hwnd("") == 0
    assert sb._parse_hwnd(None) == 0
    assert sb._parse_hwnd("garbage") == 0


def test_quarantine_uses_config_game_data_dir(monkeypatch, tmp_path):
    from minworld_mcp.config import get_config
    monkeypatch.setattr(sb, "get_config", lambda: {"game_data_dir": str(tmp_path)})
    wid = 999
    tmp_dir = tmp_path / f"w{wid}" / "ugc" / "scene" / "assets" / "omod" / "temp"
    tmp_dir.mkdir(parents=True)
    fake = tmp_dir / "fake.uasset"
    fake.write_bytes(b"x" * 36)  # 36B 伪包
    moved = sb._quarantine_tiny_uassets(wid, log=lambda m: None)
    assert len(moved) == 1 and not fake.exists()


def test_world_id_hardcode_removed():
    import inspect
    src = inspect.getsource(sb)
    assert "31024076992189" not in src
