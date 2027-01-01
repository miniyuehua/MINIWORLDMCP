"""exemplars.py（教师 few-shot 范例库）测试：双源合并、信任加权、k 截断、
propose teacher_direct 自动附范例、故障容错。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from minworld_mcp import exemplars as ex
from minworld_mcp import plan_cache as pc
from minworld_mcp import plan_student as ps
from minworld_mcp import replay
from minworld_mcp import route_learner as rl

TRAIN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "training"

TASK = {"task": "wall", "params": {"origin": [0, 7, 0], "axis": "x", "length": 5,
                                   "height": 3, "thickness": 1, "blockid": 605}}
_GOLD = [{"op": "block_fill", "origin": [0, 7, 0], "dims": [5, 3, 1],
          "blockid": 605, "id": "wall"}]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "REPLAY_PATH", tmp_path / "replay_buffer.jsonl")
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "plan_cache.json")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "prop.jsonl")
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "fb.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade.json")
    pc._reset()
    rl._CASCADE = None
    yield tmp_path
    pc._reset()
    rl._CASCADE = None


def test_for_task_merges_both_sources_and_verified_gets_trust_bonus(env, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    cache_task = {"task": "wall", "params": {"origin": [1, 7, 1], "axis": "x",
                                             "length": 5, "height": 3,
                                             "thickness": 1, "blockid": 605}}
    pc.put_skeleton(cache_task, [{"op": "block_fill", "id": "wall"}])
    assert replay.add(TASK, _GOLD, source="student_verified")["ok"] is True
    out = ex.for_task(TASK, k=3)
    assert out["ok"] is True and len(out["exemplars"]) == 2
    srcs = {e["origin_src"] for e in out["exemplars"]}
    assert srcs == {"replay_verified", "plan_cache"}
    assert out["exemplars"][0]["origin_src"] == "replay_verified"  # 真值 +1.0 置顶
    scores = [e["score"] for e in out["exemplars"]]
    assert scores == sorted(scores, reverse=True)


def test_for_task_caps_at_k(env, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    for i in range(5):
        pc.put_skeleton({"task": "tower", "params": {"origin": [i, 7, i], "height": 3 + i,
                                                     "blockid": 605}},
                        [{"op": "block_fill", "id": "tower"}])
    out = ex.for_task({"task": "tower", "params": {"origin": [0, 7, 0], "height": 4,
                                                   "blockid": 605}}, k=2)
    assert len(out["exemplars"]) == 2


def test_for_task_fault_tolerant(env, monkeypatch):
    """双源全挂（路径异常）→ 空集而非抛错（绝不阻塞教师路径）。"""
    monkeypatch.setattr(replay, "REPLAY_PATH", "Z:/nope/broken.jsonl")
    monkeypatch.setattr(pc, "CACHE_PATH", "Z:/nope/broken.json")
    pc._reset()
    out = ex.for_task(TASK, k=3)
    assert out["ok"] is True and out["exemplars"] == []


@pytest.mark.usefixtures("env")
def test_propose_attaches_exemplars_when_teacher_direct():
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    ps._RUNTIME = None  # 确保走真实运行时（env 已重定向账本路径）
    replay.add(TASK, _GOLD, source="teacher_revision")
    orig = ps._router_hint
    monkey_hint = lambda task: {"arm": "teacher_direct", "method": "test_forced"}
    ps._router_hint = monkey_hint
    try:
        r = ps.propose(TASK)
        assert r["router"]["arm"] == "teacher_direct"
        assert r["teacher_exemplars"]["ok"] is True
        assert r["teacher_exemplars"]["exemplars"][0]["origin_src"] == "replay_verified"
    finally:
        ps._router_hint = orig


@pytest.mark.usefixtures("env")
def test_propose_omits_exemplars_when_student_first():
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    orig = ps._router_hint
    ps._router_hint = lambda task: {"arm": "student_first", "method": "test_forced"}
    try:
        r = ps.propose(TASK)
        assert "teacher_exemplars" not in r
    finally:
        ps._router_hint = orig
