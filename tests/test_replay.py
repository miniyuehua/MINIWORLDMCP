"""D2 ③ replay buffer 测试：入 buffer / 封闭词表拒绝 / 触发阈值 / 清空 / 反馈回流钩子。"""

import json
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from minworld_mcp import replay, plans
from minworld_mcp.plan_student import record_feedback

import minworld_mcp.plan_student as ps
import minworld_mcp.route_learner as rl


@pytest.fixture()
def tmp_env(monkeypatch, tmp_path):
    monkeypatch.setattr(replay, "REPLAY_PATH", tmp_path / "replay_buffer.jsonl")
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "student_feedback.jsonl")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "student_proposals.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade_router.json")
    rl._CASCADE = None
    yield tmp_path
    rl._CASCADE = None


_GOLD = [{"op": "block_fill", "origin": [0, 7, 0], "dims": [4, 3, 1],
          "blockid": 410, "id": "wall"},
         {"op": "verify_blocks", "origin": [0, 7, 0], "dims": [4, 3, 1],
          "expect_blockid": 410, "sample_rate": 0.02}]
_TASK = {"task": "wall", "params": {"origin": [0, 7, 0], "axis": "x",
                                    "length": 4, "height": 3, "thickness": 1,
                                    "blockid": 410}}


def test_add_teacher_revision_roundtrip(tmp_env):
    r = replay.add(_TASK, _GOLD, source="teacher_revision")
    assert r["ok"] is True and r["count"] == 1
    assert r["by_source"]["teacher_revision"] == 1
    loaded = replay.load()
    assert loaded[0]["task"] == _TASK and loaded[0]["plan"] == _GOLD


def test_add_rejects_unknown_source(tmp_env):
    r = replay.add(_TASK, _GOLD, source="bogus")
    assert r["ok"] is False and replay.stats()["count"] == 0


def test_add_rejects_plan_failing_closed_vocab(tmp_env):
    bad = [{"op": "teleport_to_moon", "target": "luna"}]
    r = replay.add(_TASK, bad, source="teacher_revision")
    assert r["ok"] is False and "封闭词表" in r["error"]
    assert replay.stats()["count"] == 0  # 坏数据绝不入 buffer


def test_retrain_hint_on_threshold(tmp_env, monkeypatch):
    monkeypatch.setattr(replay, "RETRIGGER_N", 3)
    hints = []
    for i in range(3):
        task = dict(_TASK, params=dict(_TASK["params"], length=4 + i))
        r = replay.add(task, _GOLD, source="teacher_revision")
        hints.append(r["retrain_hint"])
    assert hints[0] is None and hints[1] is None
    assert hints[2] is not None and "--replay" in hints[2]["command"]
    # 第 4 条不再触发（每满 N 条提示一次）
    assert replay.add(_TASK, _GOLD, source="teacher_revision")["retrain_hint"] is None


def test_clear_empties_buffer(tmp_env):
    replay.add(_TASK, _GOLD, source="teacher_revision")
    r = replay.clear()
    assert r == {"ok": True, "cleared": 1}
    assert replay.stats()["count"] == 0


def test_record_feedback_teacher_revision_flows_to_replay(tmp_env):
    # 教师修订（accepted=False + teacher_plan + verified=True）→ teacher_revision 入 buffer
    ps._remember_proposal("p1", _TASK, _GOLD)  # 学生原提案（task 从登记取回）
    teacher_plan = [dict(_GOLD[0], dims=[5, 3, 1]),
                    dict(_GOLD[1], dims=[5, 3, 1])]
    r = record_feedback("p1", accepted=False, teacher_plan=teacher_plan, verified=True)
    assert r["recorded"] and r["arm"] == "teacher_direct"
    assert r["replay"]["ok"] is True and r["replay"]["by_source"]["teacher_revision"] == 1
    loaded = replay.load()
    assert loaded[0]["plan"] == teacher_plan  # buffer 存的是教师修订版（新金标）


def test_record_feedback_verified_student_flows_to_replay(tmp_env):
    # 学生提案被接受且回读通过 → student_verified 入 buffer（防遗忘回放）
    ps._remember_proposal("p2", _TASK, _GOLD)
    r = record_feedback("p2", accepted=True, verified=True)
    assert r["replay"]["ok"] is True and r["replay"]["by_source"]["student_verified"] == 1
    loaded = replay.load()
    assert loaded[0]["plan"] == _GOLD


def test_record_feedback_unverified_student_not_buffered(tmp_env):
    # verified=None（不可观察）→ 不入 buffer（数据未经环境终审）
    ps._remember_proposal("p3", _TASK, _GOLD)
    r = record_feedback("p3", accepted=True)
    assert r["replay"] is None and replay.stats()["count"] == 0


# ------------------------------------------------ 教师 few-shot：replay 真值范例

def test_replay_exemplars_rank_verified_pairs_first(tmp_env):
    t_near = {"task": "wall", "params": {"origin": [5, 7, 5], "axis": "x", "length": 4,
                                         "height": 3, "thickness": 1, "blockid": 410}}
    t_far = {"task": "tower", "params": {"origin": [0, 7, 0], "height": 8, "blockid": 605}}
    assert replay.add(t_near, _GOLD, source="teacher_revision")["ok"] is True
    assert replay.add(t_far, _GOLD, source="student_verified")["ok"] is True
    ex = replay.exemplars(t_near, k=2)
    assert len(ex) == 2
    assert ex[0]["origin_src"] == "replay_verified"
    assert ex[0]["task"]["task"] == "wall"      # 同类型+参数接近优先
    assert ex[0]["plan"] == _GOLD               # 完整金标 plan 供教师 few-shot
    assert ex[0]["score"] > 3.0                 # 含 +1.0 真值信任加权


def test_replay_exemplars_empty_buffer(tmp_env):
    assert replay.exemplars({"task": "wall", "params": {}}) == []


# ------------------------------------- buffer 解析指纹缓存（EV-CACHE-2 剖析副产品）

def test_load_buffer_memoized_until_append(tmp_env, monkeypatch):
    """buffer 未变 → 复用解析结果不重读；add 追加 → 指纹失效重解析。"""
    calls = {"n": 0}
    real_loads = json.loads

    def counted(s, **kw):
        calls["n"] += 1
        return real_loads(s, **kw)

    monkeypatch.setattr(replay.json, "loads", counted)
    try:
        replay.add({"task": "wall", "params": {"origin": [0, 7, 0]}},
                   _GOLD, source="student_verified")
        replay.load()                    # 初始解析（预热指纹缓存）
        n1 = calls["n"]
        replay.load()
        replay.load()
        assert calls["n"] == n1          # 指纹未变 → 解析复用
        replay.add({"task": "tower", "params": {"origin": [1, 7, 1], "height": 4}},
                   _GOLD, source="teacher_revision")
        replay.load()
        assert calls["n"] > n1           # append → 重解析
    finally:
        replay._BUF_CACHE["fp"], replay._BUF_CACHE["recs"] = None, None
