# -*- coding: utf-8 -*-
"""EV-FBAUTO-1 反馈自动化测试：执行侧自动捕获 + 幂等去重 + 教师修订路径。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from minworld_mcp import plans
from minworld_mcp import plan_student as ps
from minworld_mcp import replay
from minworld_mcp import plan_cache as pc
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from minworld_mcp import route_learner as rl

TRAIN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "training"
DS_PATH = TRAIN_DIR / "plans_dataset.jsonl"


def _load_samples() -> list[dict]:
    return [json.loads(l) for l in DS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]


def _pick(ttype: str) -> dict:
    for s in _load_samples():
        if s["task"]["task"] == ttype:
            return s
    raise AssertionError(f"no sample for {ttype}")


def _ledger_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


@pytest.fixture()
def fbauto(monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "student_feedback.jsonl")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "student_proposals.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade_router.json")
    monkeypatch.setattr(replay, "REPLAY_PATH", tmp_path / "replay_buffer.jsonl")
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "plan_cache.json")  # 隔离磁盘缓存：via 不得被真实缓存污染
    pc._reset()
    rl._CASCADE = None
    yield tmp_path
    pc._reset()
    rl._CASCADE = None


def _tool_json(out) -> dict:
    """CallToolResult → dict（server 工具函数直调返回 CallToolResult）。"""
    return json.loads(out.content[0].text)


# ------------------------------------------------------------- 草稿执行路径

def test_auto_capture_draft_verified_plus1(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    out = ps.auto_capture(r["proposal_id"],
                          [{"idx": 0, "op": "verify_blocks", "ok": True}])
    assert out["captured"] is True and out["matched"] == "draft"
    assert out["verified"] is True and out["reward"] == 1.0   # student_first +1
    assert out["recorded"] is True
    rows = _ledger_rows(ps.FEEDBACK_PATH)
    assert len(rows) == 1 and rows[0]["note"] == "auto:confirm"
    # replay 回流：verified 学生提案进训练 buffer
    assert replay.stats()["count"] >= 1


def test_auto_capture_dedup_on_repeat(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    res = [{"idx": 0, "op": "verify_blocks", "ok": True}]
    out1 = ps.auto_capture(r["proposal_id"], res)
    out2 = ps.auto_capture(r["proposal_id"], res)
    assert out1["captured"] is True
    assert out2["captured"] is False and out2["dedup"] is True
    assert len(_ledger_rows(ps.FEEDBACK_PATH)) == 1  # 奖励不双计


def test_manual_feedback_after_auto_dedup(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    ps.auto_capture(r["proposal_id"], [{"idx": 0, "op": "verify_blocks", "ok": True}])
    # agent 习惯性补发第一阶段（无新信息）→ 去重
    m = ps.record_feedback(r["proposal_id"], accepted=True)
    assert m["dedup"] is True and m["recorded"] is False
    assert len(_ledger_rows(ps.FEEDBACK_PATH)) == 1


def test_manual_verified_override_proceeds(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    ps.auto_capture(r["proposal_id"], [])  # 无 verify → verified=None
    # agent 手动补充真值（verified=False 与已记录 None 不同）→ 新信息，正常记账
    m = ps.record_feedback(r["proposal_id"], accepted=True, verified=False)
    assert m.get("dedup") is not True and m["recorded"] is True
    assert m["reward"] == -1.0


# ------------------------------------------------------------- 教师修订执行路径

def test_auto_capture_teacher_plan_fills_verified(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    revised = json.loads(json.dumps(r["plan"]))
    revised[0]["dims"][1] += 1  # 教师修订（仍是合法计划）
    plans.validate_ops(revised)
    # 阶段1：agent 事前登记教师修订
    ps.record_feedback(r["proposal_id"], accepted=False, teacher_plan=revised)
    revised_pid = plans.plan_id(revised)
    # 教师修订被执行 → auto 补 verified 阶段
    out = ps.auto_capture(revised_pid,
                          [{"idx": 0, "op": "verify_blocks", "ok": True}])
    assert out["captured"] is True and out["matched"] == "teacher_plan"
    assert out["proposal_id"] == r["proposal_id"]
    assert out["verified"] is True and out["arm"] == "teacher_direct"
    rows = _ledger_rows(ps.FEEDBACK_PATH)
    assert len(rows) == 2  # 阶段1 + 自动验证阶段
    assert rows[-1]["verified"] is True


# 注：不存在"未登记修订版直接执行"的生产路径——propose 只登记学生草案，教师修订版
# 要么经阶段1登记 teacher_plan（上一测试覆盖），要么不匹配任何提案（无自动反馈，
# 由 agent 手动补）。匹配到提案即视为草案原样执行（accepted=True）是正确的生产语义。


def test_auto_capture_no_verify_op_leaves_verified_none(fbauto):
    s = _pick("wall")
    r = ps.propose(s["task"])
    plan_no_verify = [o for o in r["plan"] if o["op"] != "verify_blocks"]
    pid_no_verify = plans.plan_id(plan_no_verify)
    ps._remember_proposal(pid_no_verify, s["task"], plan_no_verify, "distilled_student")
    out = ps.auto_capture(pid_no_verify, [{"idx": 0, "op": "block_fill", "ok": True}])
    assert out["captured"] is True
    assert out["verified"] is None          # 不虚构验证真值
    rows = _ledger_rows(ps.FEEDBACK_PATH)
    assert rows[-1]["reward"] == 0.0        # student_first verified=None → 0


def test_auto_capture_no_matching_proposal(fbauto):
    out = ps.auto_capture("deadbeefdeadbeef", [{"idx": 0, "op": "verify_blocks", "ok": True}])
    assert out["captured"] is False and out["why"] == "no_matching_proposal"


# ------------------------------------------------------------- server 接线

def test_mw_plan_execute_attaches_auto_feedback(fbauto, monkeypatch):
    from minworld_mcp import server
    s = _pick("wall")
    r = ps.propose(s["task"])
    fake = {"ok": True, "plan_id": r["proposal_id"],
            "results": [{"idx": 0, "op": "verify_blocks", "ok": True}]}
    monkeypatch.setattr(plans, "execute", lambda ops, confirm=False: fake)
    out = server.mw_plan(ops=r["plan"], mode="execute", confirm=True)
    d = _tool_json(out)
    assert d["ok"] is True
    assert d["auto_feedback"]["captured"] is True
    assert d["auto_feedback"]["verified"] is True


def test_mw_plan_execute_no_match_no_attachment(fbauto, monkeypatch):
    from minworld_mcp import server
    fake = {"ok": True, "plan_id": "notaplanid0000000",
            "results": [{"idx": 0, "op": "block_fill", "ok": True}]}
    monkeypatch.setattr(plans, "execute", lambda ops, confirm=False: fake)
    out = server.mw_plan(ops=[{"op": "scene_commit"}], mode="execute", confirm=True)
    d = _tool_json(out)
    assert d["ok"] is True
    assert "auto_feedback" not in d  # 非提案计划保持响应干净
