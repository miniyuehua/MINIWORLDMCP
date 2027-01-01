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



# ------------------------------------------------- cascade LinUCB（D2 修订版）

@pytest.fixture()
def cascade(monkeypatch, tmp_path):
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade_router.json")
    rl._CASCADE = None
    yield
    rl._CASCADE = None


_WALL = {"task": "wall", "params": {"origin": [0, 20, 0], "axis": "x", "length": 8,
                                    "height": 3, "thickness": 1, "blockid": 410}}


def test_cascade_features_deterministic_and_expected_dim():
    x1 = rl.cascade_features(_WALL)
    x2 = rl.cascade_features(_WALL)
    from minworld_mcp.plan_student import TASK_TYPES
    n = 1 + len(TASK_TYPES) + 1
    assert len(x1) == n and x1 == x2 and x1[0] == 1.0  # [1, one-hot(8), log1p(规模)]
    assert x1[1] == 1.0  # wall one-hot
    z = rl.cascade_features({"task": "unknown_type", "params": {}})
    assert z[1:1 + 8] == [0.0] * 8 and len(z) == n


def test_cascade_cold_start_explores_teacher(cascade):
    s = rl.cascade_select(_WALL)
    assert s["method"] == "linucb_cascade"
    assert s["arm"] == "teacher_direct"  # 无数据 → 教师臂不确定性红利驱动先探索
    assert s["bonus"]["student_first"] == 0.0  # 探索加权修正：学生臂红利恒 0


def test_cascade_exploration_bonus_only_teacher_and_alpha_monotonic(cascade):
    rl.cascade_update("teacher_direct", 1.0, _WALL)
    lo = rl.cascade_select(_WALL, alpha=0.05)
    hi = rl.cascade_select(_WALL, alpha=0.5)
    assert lo["bonus"]["student_first"] == 0.0 and hi["bonus"]["student_first"] == 0.0
    assert hi["bonus"]["teacher_direct"] > lo["bonus"]["teacher_direct"] > 0.0


def test_cascade_student_wins_after_verified_successes(cascade):
    for _ in range(20):
        rl.cascade_update("student_first", 1.0, _WALL)
    s = rl.cascade_select(_WALL)
    assert s["arm"] == "student_first"
    assert s["p_mean"]["student_first"] > s["scores"]["teacher_direct"]


def test_cascade_unobservable_student_reward_zero_leaves_mean(cascade):
    before = rl.cascade_select(_WALL)["p_mean"]["student_first"]
    rl.cascade_update("student_first", 0.0, _WALL)  # verified=None → reward 0
    after = rl.cascade_select(_WALL)["p_mean"]["student_first"]
    assert after == before == 0.0  # b 不动
    assert rl.cascade_stats()["arms"]["student_first"] == 1  # 但 A 已收缩


def test_cascade_persistence_roundtrip(cascade):
    for _ in range(5):
        rl.cascade_update("teacher_direct", 1.0, _WALL)
    s1 = rl.cascade_select(_WALL)
    rl._CASCADE = None  # 模拟进程重启
    s2 = rl.cascade_select(_WALL)
    assert s1["scores"] == s2["scores"] and s2["samples"]["teacher_direct"] == 5


def test_cascade_corrupt_state_falls_back_to_cold_start(cascade, tmp_path):
    rl.CASCADE_STATE_PATH.write_text("{broken json", encoding="utf-8")
    rl._CASCADE = None
    s = rl.cascade_select(_WALL)
    assert s["method"] == "linucb_cascade" and s["arm"] == "teacher_direct"


def test_cascade_update_rejects_unknown_arm(cascade):
    r = rl.cascade_update("bogus_arm", 1.0, _WALL)
    assert r["ok"] is True and r["samples"]["student_first"] == 0
    assert "bogus_arm" not in r["samples"]


# ------------------------------------- S2 联动：cascade_decay（version_rebase 钩子）

def test_decay_scales_ab_and_boosts_teacher_bonus(cascade):
    for _ in range(12):
        rl.cascade_update("teacher_direct", 1.0, _WALL)
    before = rl.cascade_select(_WALL)
    r = rl.cascade_decay(reason="test drift")
    after = rl.cascade_select(_WALL)
    assert r["ok"] and r["decayed_arms"] == ["teacher_direct"]
    assert r["alpha"] == [round(before["alpha"], 4), 0.2]  # 0.1 * 2.0
    # A/b 缩放 → 教师臂不确定性红利自动回升
    assert after["bonus"]["teacher_direct"] > before["bonus"]["teacher_direct"]
    # n 同步衰减降低稳态自信
    st = rl.cascade_stats()
    assert st["arms"]["teacher_direct"] == int(12 * 0.3)
    assert st["last_rebase"]["reason"] == "test drift"


def test_decay_few_samples_only_boosts_alpha(cascade):
    rl.cascade_update("teacher_direct", 1.0, _WALL)  # 1 条 < MIN_SAMPLES=10
    sel_before = rl.cascade_select(_WALL)
    r = rl.cascade_decay()
    sel_after = rl.cascade_select(_WALL)
    assert r["decayed_arms"] == [] and r["samples_before"] == 1
    assert r["alpha"] == [0.1, 0.2]
    # A/b 未缩放 → 红利只随 α 线性增长（×2）
    assert sel_after["bonus"]["teacher_direct"] == pytest.approx(
        sel_before["bonus"]["teacher_direct"] * 2)


def test_decay_alpha_capped(cascade):
    for _ in range(3):
        rl.cascade_decay()
    assert rl.cascade_stats()["alpha"] == rl.CASCADE_ALPHA_MAX


def test_decay_persists_last_rebase_across_restart(cascade):
    rl.cascade_decay(reason="version_rebase verdict=auto_rebase_ready")
    rl._CASCADE = None  # 模拟进程重启
    lr = rl.cascade_stats()["last_rebase"]
    assert lr["reason"] == "version_rebase verdict=auto_rebase_ready"
    assert lr["alpha"] == [0.1, 0.2]


def test_decay_on_corrupt_state_still_succeeds(cascade):
    rl.CASCADE_STATE_PATH.write_text("{broken", encoding="utf-8")
    rl._CASCADE = None
    r = rl.cascade_decay()
    assert r["ok"] is True and r["decayed_arms"] == []  # 冷启动：只提 α


# ------------------------------------- 语义面扩展：级联特征维度漂移自动遗忘

def test_cascade_stale_dim_arms_forgotten_on_vocab_expansion(cascade):
    # 模拟旧词表（5 任务类型 → 7 维特征）残留状态
    stale_A = [[1.0 if i == j else 0.0 for j in range(7)] for i in range(7)]
    rl.CASCADE_STATE_PATH.write_text(json.dumps({
        "A": {"student_first": stale_A, "teacher_direct": stale_A},
        "b": {"student_first": [1.0] * 7, "teacher_direct": [0.5] * 7},
        "n": {"student_first": 9, "teacher_direct": 3},
        "tau": 0.5, "alpha": 0.1}, ensure_ascii=False), encoding="utf-8")
    rl._CASCADE = None
    s = rl.cascade_select(_WALL)  # 8 类词表 → 10 维特征
    # 陈旧臂被遗忘：教师臂回冷启动探索（bonus=α），学生臂无数据
    assert s["arm"] == "teacher_direct" and s["bonus"]["teacher_direct"] > 0
    st = rl.cascade_stats()
    assert st["arms"] == {"student_first": 0, "teacher_direct": 0}
    assert st["vocab_drift"]["forgotten"] == ["student_first", "teacher_direct"]
    assert st["vocab_drift"]["feature_dim"] == 10
    # 遗忘事件持久化（重启可读）
    rl._CASCADE = None
    assert rl.cascade_stats()["vocab_drift"]["feature_dim"] == 10


def test_cascade_no_false_drift_when_dims_match(cascade):
    for _ in range(3):
        rl.cascade_update("student_first", 1.0, _WALL)
    rl.cascade_select(_WALL)
    st = rl.cascade_stats()
    assert st["vocab_drift"] is None and st["arms"]["student_first"] == 3


# ------------------------------------- 拟合权重指纹缓存（EV-CACHE-1 剖析副产品）

def test_linear_fit_memoized_by_ledger_fingerprint(ledger, monkeypatch):
    """账本未变 → 复用拟合权重（不重跑 SGD）；账本变化 → 立即重拟合。"""
    monkeypatch.setattr(rl, "N_WARM", 3)
    rl._FIT_WEIGHTS.clear()
    calls = {"n": 0}
    orig = rl._fit_logistic

    def counted(X, y, **kw):
        calls["n"] += 1
        return orig(X, y, **kw)

    monkeypatch.setattr(rl, "_fit_logistic", counted)
    try:
        for i in range(4):
            _rec(ledger, "block_write", "mw_native_block_write", i % 4 != 3, n_items=10 * i)
        _rec(ledger, "block_write", "mw_block_place_blocks", True, n_items=5)
        r1 = rl.suggest("block_write", n_items=20, bridge_online=True)
        r2 = rl.suggest("block_write", n_items=30, bridge_online=True)
        assert r1["method"] == "linear_context" and r2["method"] == "linear_context"
        assert calls["n"] == 1  # 账本指纹未变 → 权重复用
        _rec(ledger, "block_write", "mw_native_block_write", True, n_items=1)
        r3 = rl.suggest("block_write", n_items=20, bridge_online=True)
        assert r3["method"] == "linear_context"
        assert calls["n"] == 2  # 指纹变化 → 重拟合
    finally:
        rl._FIT_WEIGHTS.clear()


# ------------------------------------- 账本解析指纹缓存（EV-CACHE-2 剖析副产品）

def test_parse_ledger_memoized_by_fingerprint(ledger, monkeypatch):
    """账本未变 → suggest 不再重解析文件；append 改指纹 → 重新解析。"""
    _rec(ledger, "block_write", "mw_native_block_write", True, n_items=3)
    _rec(ledger, "block_write", "mw_block_place_blocks", False, n_items=1)
    rl._PARSED["fp"], rl._PARSED["recs"] = None, []
    calls = {"n": 0}
    real_loads = json.loads

    def counted(s, **kw):
        calls["n"] += 1
        return real_loads(s, **kw)

    monkeypatch.setattr(rl.json, "loads", counted)
    r1 = rl.suggest("block_write")
    n1 = calls["n"]
    assert n1 >= 2
    r2 = rl.suggest("block_write")
    assert calls["n"] == n1        # 指纹未变 → 解析结果复用
    _rec(ledger, "block_write", "mw_native_block_write", True, n_items=2)
    r3 = rl.suggest("block_write")
    assert calls["n"] > n1         # append → 指纹变化 → 重新解析
    assert r3["samples"] == 3
