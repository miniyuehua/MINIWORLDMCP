"""plan_ir / mw_plan 引擎测试：封闭词表、批量合并、成本干跑、幂等重放、门控。"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from minworld_mcp import plans


# ---------------------------------------------------------------- validate

def test_validate_rejects_unknown_op_loudly():
    with pytest.raises(plans.PlanError) as e:
        plans.validate_ops([{"op": "wall", "x": 1}])
    assert e.value.code == "UNKNOWN_OP"
    assert "封闭词表" in e.value.message


def test_validate_requires_params_and_types():
    with pytest.raises(plans.PlanError) as e:
        plans.validate_ops([{"op": "block_fill", "origin": [0, 0, 0], "dims": [2, 2, 2]}])
    assert e.value.code == "PARAM_MISSING"
    with pytest.raises(plans.PlanError) as e2:
        plans.validate_ops([{"op": "block_fill", "origin": [0, 0, 0], "dims": [2, 0, 2], "blockid": 1}])
    assert e2.value.code == "PARAM_VALUE"
    with pytest.raises(plans.PlanError) as e3:
        plans.validate_ops([{"op": "lua"}])
    assert e3.value.code == "PARAM_MISSING"


def test_validate_caps_batch_size():
    with pytest.raises(plans.PlanError) as e:
        plans.validate_ops([{"op": "block_write", "items": [[0, 0, 0, 1, 0]] * (plans.MAX_ITEMS_PER_BATCH + 1)}])
    assert e.value.code == "PARAM_VALUE"


# ---------------------------------------------------------------- merge

def test_fill_expansion_and_adjacent_merge():
    ops = [
        {"op": "block_fill", "origin": [100, 20, 100], "dims": [10, 1, 10], "blockid": 410},
        {"op": "block_fill", "origin": [150, 20, 100], "dims": [10, 1, 10], "blockid": 410},
        {"op": "block_fill", "origin": [200, 20, 100], "dims": [10, 1, 10], "blockid": 410},
    ]
    merged, stats = plans.expand_and_merge(ops)
    assert len(merged) == 1 and merged[0]["op"] == "block_write"
    assert len(merged[0]["items"]) == 300
    assert stats["fills_expanded"] == 3 and stats["batches"] == 1
    # 非相邻写块不合并（语义顺序保持）
    ops2 = ops + [{"op": "lua", "code": "return 1"}] + [
        {"op": "block_fill", "origin": [0, 20, 0], "dims": [1, 1, 1], "blockid": 1}]
    merged2, _ = plans.expand_and_merge(ops2)
    write_batches = [o for o in merged2 if o["op"] == "block_write"]
    assert len(write_batches) == 2 and merged2[-2]["op"] == "lua"


def test_dry_run_reports_cost_and_gates():
    ops = [
        {"op": "block_fill", "origin": [10000, 20, 10000], "dims": [32, 1, 32], "blockid": 410},
        {"op": "verify_blocks", "origin": [10000, 20, 10000], "dims": [32, 1, 32],
         "expect_blockid": 410, "sample_rate": 0.05},
    ]
    r = plans.dry_run(plans.validate_ops(ops))
    assert r["optimization"]["batches"] == 1
    # 精确断言：1 次写 + 51 次抽样回读（0.05*1024=51）
    assert r["rtt_count"] == 1 + 51
    assert r["est_ms"] > 0
    assert any(b["backend"] == "native_cpp_slot85" for b in r["backends"])
    assert any("抽样" in w for w in r["warnings"])


def test_dry_run_backend_selection_uses_learner_when_warm(monkeypatch):
    class FakeLearner:
        @staticmethod
        def suggest(intent):
            if intent == "block_write":
                return {"method": "beta_bandit", "samples": 9,
                        "routes": [{"route": "mw_native_block_write", "score": 0.9}]}
            return {"method": "cold_static", "routes": []}
    import minworld_mcp.route_learner as rl
    monkeypatch.setattr(rl, "suggest", FakeLearner.suggest, raising=False)
    r = plans.dry_run([{"op": "block_fill", "origin": [0, 0, 0], "dims": [2, 1, 2], "blockid": 1}])
    bw = next(b for b in r["backends"] if b["op"] == "block_write")
    assert bw["backend"] == "native_cpp_slot85" and "route_learner" in bw["why"]


# ---------------------------------------------------------------- execute

def test_execute_requires_confirm_for_writes():
    with pytest.raises(plans.PlanError) as e:
        plans.execute([{"op": "block_fill", "origin": [0, 0, 0], "dims": [1, 1, 1], "blockid": 1}])
    assert e.value.code == "PLAN_CONFIRM_REQUIRED"


def test_execute_idempotent_replay_and_break_on_failure(monkeypatch):
    calls = {"n": 0}

    def fake_write(op, sel):
        calls["n"] += 1
        return {"ok": True, "written": len(op["items"])}

    monkeypatch.setitem(plans._EXEC, ("block_write", "native_cpp_slot85"), fake_write)
    ops = [{"op": "block_fill", "origin": [0, 0, 0], "dims": [2, 1, 2], "blockid": 1}]
    r1 = plans.execute(ops, confirm=True)
    assert r1["ok"] and calls["n"] == 1
    pid = r1["plan_id"]
    # 重放：全部跳过
    r2 = plans.execute(ops, confirm=True)
    assert r2["plan_id"] == pid and calls["n"] == 1
    assert all(x.get("skipped") for x in r2["results"])
    # 失败即停：第一个 op 失败后不再执行后续
    def fail_write(op, sel):
        return {"ok": False, "error": "boom"}
    monkeypatch.setitem(plans._EXEC, ("block_write", "native_cpp_slot85"), fail_write)
    ops3 = ops + [{"op": "block_fill", "origin": [5, 0, 0], "dims": [1, 1, 1], "blockid": 1}]
    r3 = plans.execute(ops3, confirm=True)
    assert r3["ok"] is False and len([x for x in r3["results"] if not x.get("skipped")]) == 1


def test_execute_records_experience(monkeypatch):
    recs = []
    import minworld_mcp.route_learner as rl
    monkeypatch.setattr(rl, "record", lambda *a, **k: recs.append((a, k)), raising=False)
    monkeypatch.setitem(plans._EXEC, ("block_write", "native_cpp_slot85"),
                        lambda op, sel: {"ok": True})
    plans.execute([{"op": "block_fill", "origin": [77, 0, 77], "dims": [3, 1, 3], "blockid": 1}], confirm=True)
    assert recs and recs[0][0][0] == "block_write"


def test_validate_accepts_full_vocab():
    ops = [
        {"op": "block_fill", "origin": [0, 0, 0], "dims": [2, 2, 2], "blockid": 410},
        {"op": "verify_blocks", "origin": [0, 0, 0], "dims": [2, 2, 2], "expect_blockid": 410},
        {"op": "model_import", "asset_id": "UGCObj_123"},
        {"op": "lua", "code": "return 1"},
        {"op": "scene_commit"},
    ]
    assert len(plans.validate_ops(ops)) == 5


# ------------------------------------- 形状化验证语义（EV-SEM-V2：allow_empty/expect_count）

def test_verify_shaped_semantics(monkeypatch):
    """阶梯 bbox 15 格中 6 格有料（expect 605）、9 格合法空：shaped → ok=True；
    同一场景无 allow_empty（实心语义）→ 9 空格全判失配。全量覆盖时校验占格数。"""
    from minworld_mcp import plans, native_ops
    occ = {(0, 0, 0), (2, 0, 0), (2, 1, 0), (4, 0, 0), (4, 1, 0), (4, 2, 0)}  # 3 级阶梯
    monkeypatch.setattr(native_ops, "block_get",
                        lambda x, y, z: {"blockid": 605 if (x, y, z) in occ else 0})
    shaped = {"op": "verify_blocks", "origin": [0, 0, 0], "dims": [5, 3, 1],
              "expect_blockid": 605, "sample_rate": 1.0,
              "allow_empty": True, "expect_count": 6}
    r = plans._exec_verify(shaped, {})
    assert r["ok"] is True and r["mismatches"] == 0
    assert r["occupied"] == 6 and r["full_cover"] is True

    wrong_count = dict(shaped, expect_count=7)
    assert plans._exec_verify(wrong_count, {})["ok"] is False  # 占格数不符

    solid = {"op": "verify_blocks", "origin": [0, 0, 0], "dims": [5, 3, 1],
             "expect_blockid": 605, "sample_rate": 1.0}
    rs = plans._exec_verify(solid, {})
    assert rs["ok"] is False and rs["mismatches"] == 9  # 实心语义：合法空格也是失配

    wrong_material = dict(shaped, expect_count=6)
    occ_wrong = occ | {(1, 0, 0)}
    monkeypatch.setattr(native_ops, "block_get",
                        lambda x, y, z: {"blockid": 112 if (x, y, z) == (1, 0, 0)
                                         else (605 if (x, y, z) in occ else 0)})
    assert plans._exec_verify(wrong_material, {})["ok"] is False  # 异料仍被抓
