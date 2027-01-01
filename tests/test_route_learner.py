"""route_learner：学习型路由核心测试（冷启动/频带臂/线性上下文/递归上卷/自动记录）。"""

import importlib.util
import json
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from minworld_mcp import route_learner as rl


@pytest.fixture()
def ledger(monkeypatch, tmp_path):
    p = tmp_path / "routing_experience.jsonl"
    monkeypatch.setattr(rl, "LEDGER_PATH", p)
    return p


def _rec(p, intent, route, ok, lat=10.0, n_items=0):
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": 1.0, "intent": intent, "route": route, "ok": ok,
                            "latency_ms": lat, "n_items": n_items}) + "\n")


def test_cold_start_falls_back_to_static_table(ledger):
    s = rl.suggest("block_write")
    assert s["method"] == "cold_static" and s["samples"] == 0
    assert s["routes"] and s["routes"][0]["route"] == "mw_native_block_write"
    assert "31µs" in s["routes"][0]["why"]


def test_bandit_prefers_proven_route(ledger):
    for _ in range(6):
        _rec(ledger, "block_write", "mw_native_block_write", True, lat=31.0)
    for _ in range(6):
        _rec(ledger, "block_write", "mw_lua_exec", False, lat=900.0)
    s = rl.suggest("block_write")
    assert s["method"] == "beta_bandit" and s["samples"] == 12
    assert s["routes"][0]["route"] == "mw_native_block_write"
    assert s["routes"][0]["success_rate"] > 0.7
    assert s["routes"][1]["success_rate"] < 0.3


def test_hierarchical_rollup_child_to_parent(ledger):
    for _ in range(4):
        _rec(ledger, "block_write.bulk", "mw_native_block_write", True, lat=25.0)
    s = rl.suggest("block_write.bulk")
    assert s["method"] == "beta_bandit"
    assert s["routes"][0]["route"] == "mw_native_block_write"
    # 父 intent 也能吸收子样本（上卷单向：父建议含子记录）
    s2 = rl.suggest("block_write")
    assert s2["samples"] == 4


def test_linear_context_learns_size_dependent_route(ledger):
    # 合成可分数据：native 任意尺寸都稳（全成功，退化臂走 Beta 外推）；
    # Lua 小批量成功、大批量必败——模型必须学到尺寸依赖。
    for i in range(30):
        _rec(ledger, "block_write", "mw_native_block_write", True, lat=31.0, n_items=5000)
    for i in range(30):
        _rec(ledger, "block_write", "mw_lua_exec", True, lat=5.0, n_items=10)
    for i in range(30):
        _rec(ledger, "block_write", "mw_lua_exec", False, lat=900.0, n_items=5000)
    s = rl.suggest("block_write", n_items=5000)
    assert s["method"] == "linear_context"
    by_route = {r["route"]: r for r in s["routes"]}
    best = max(s["routes"], key=lambda r: r.get("score", -1))
    assert best["route"] == "mw_native_block_write"
    # 模型学到：大批量 Lua 成功率低、小批量高（尺寸依赖被特征捕捉）
    assert by_route["mw_lua_exec"]["p_success"] < 0.5
    s2 = rl.suggest("block_write", n_items=10)
    by2 = {r["route"]: r for r in s2["routes"]}
    assert by2["mw_lua_exec"]["p_success"] > by2["mw_lua_exec"]["score"] - 1.0  # sanity
    assert by2["mw_lua_exec"]["p_success"] > 0.7
    # native 是退化臂：显式标 extrapolated，分数取后验均值
    assert by_route["mw_native_block_write"].get("extrapolated") is True


def test_malformed_lines_ignored_and_suggest_for_recent(ledger):
    with ledger.open("a", encoding="utf-8") as f:
        for _ in range(4):
            f.write(json.dumps({"ts": 1.0, "intent": "block_write", "route": "mw_native_block_write",
                                "ok": True, "latency_ms": 31.0, "n_items": 100}) + "\n")
            f.write(json.dumps({"ts": 1.0, "intent": "block_write", "route": "mw_lua_exec",
                                "ok": False, "latency_ms": 900.0, "n_items": 100}) + "\n")
        f.write("not-json-at-all\n")
    s = rl.suggest_for_recent()
    assert s and s[0]["intent"] == "block_write" and s[0]["method"] == "beta_bandit"


def test_suggest_for_recent_skips_single_arm_intents(ledger):
    with ledger.open("a", encoding="utf-8") as f:
        for _ in range(5):
            f.write(json.dumps({"ts": 1.0, "intent": "mw_ping", "route": "mw_ping",
                                "ok": True, "latency_ms": 1.0, "n_items": 0}) + "\n")
    assert rl.suggest_for_recent() == []  # 单臂 intent 无选择可学，不进建议


def test_brief_routing_includes_experience():
    from minworld_mcp import brief
    r = brief._routing()
    assert "suggestions" in r and "experience" in r
    assert isinstance(r["experience"].get("total_samples"), int)


def test_trim_keeps_tail(ledger, monkeypatch):
    monkeypatch.setattr(rl, "_LEDGER_MAX_BYTES", 1)
    rl.record("block_write", "mw_native_block_write", True, 31.0)
    assert ledger.exists()


def test_record_call_maps_tools_to_intents(ledger):
    rl.record_call("mw_native_block_write", True, 31.0, {"written": 1000})
    rl.record_call("mw_totally_unknown_tool", True, 5.0)
    recs = [json.loads(l) for l in ledger.read_text(encoding="utf-8").splitlines() if l.startswith("{")]
    assert recs[0]["intent"] == "block_write" and recs[0]["n_items"] == 1000
    assert recs[1]["intent"] == "mw_totally_unknown_tool"

