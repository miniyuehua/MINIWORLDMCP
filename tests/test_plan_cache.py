"""plan_cache（EV-CACHE-1 形状键缓存）测试：键语义、持久层、失效链路、
propose 快路径平移等价、cache_hit 独立记账。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from minworld_mcp import plan_cache as pc
from minworld_mcp import plan_student as ps
from minworld_mcp import route_learner as rl

TRAIN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "training"

TASK = {"task": "wall", "params": {"origin": [0, 7, 0], "axis": "x", "length": 5,
                                   "height": 3, "thickness": 1, "blockid": 605}}


@pytest.fixture()
def _tmp_cache(tmp_path, monkeypatch):
    """缓存指向 tmp 并重置单例（每个测试独立进程级状态）。"""
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "plan_cache.json")
    pc._reset()
    yield
    pc._reset()


# ---------------------------------------------------------------- 键语义

def test_shape_key_ignores_origin_only():
    a = pc.shape_key(TASK)
    b = pc.shape_key({**TASK, "params": {**TASK["params"], "origin": [100, 20, -300]}})
    assert a == b  # EV-CACHE-1 实测：骨架与 origin 无关


def test_shape_key_sensitive_to_semantic_params():
    base = pc.shape_key(TASK)
    for delta in ({"length": 6}, {"blockid": 410}, {"axis": "z"}, {"height": 4}):
        t = {**TASK, "params": {**TASK["params"], **delta}}
        assert pc.shape_key(t) != base


def test_shape_key_rejects_bad_descriptor():
    with pytest.raises(ValueError):
        pc.shape_key({"params": {}})
    with pytest.raises(ValueError):
        pc.shape_key({"task": "wall", "params": "bad"})


# ---------------------------------------------------------------- 持久层

def test_put_get_roundtrip(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    assert pc.get_skeleton(TASK) is None
    pc.put_skeleton(TASK, [{"op": "block_fill", "id": "wall"}])
    sk, info = pc.get_skeleton(TASK)
    assert sk == [{"op": "block_fill", "id": "wall"}]
    assert info["shape_key_hits"] == 1
    assert pc.stats()["entries"] == 1


def test_persistence_across_reload(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    pc.put_skeleton(TASK, [{"op": "block_fill"}])
    pc._reset()  # 模拟进程重启（内存热层清空）
    assert pc.get_skeleton(TASK) is not None  # 磁盘持久层兜底（跨会话预热）


def test_student_retrain_invalidates_whole_table(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    pc.put_skeleton(TASK, [{"op": "block_fill"}])
    monkeypatch.setattr(pc, "student_hash", lambda: "S2")  # 重训 → 指纹变化
    assert pc.get_skeleton(TASK) is None
    assert pc.stats()["entries"] == 0


def test_external_change_visible_without_restart(_tmp_cache, monkeypatch):
    """另一进程（version_rebase 钩子/策展）改写缓存文件 → 运行中进程 mtime 感知。"""
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    pc.put_skeleton(TASK, [{"op": "block_fill"}])
    d = json.loads(pc.CACHE_PATH.read_text(encoding="utf-8"))
    d["entries"] = {}
    d["invalidated"] = {"reason": "external_process"}
    pc.CACHE_PATH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    st = pc.CACHE_PATH.stat()
    os.utime(pc.CACHE_PATH, (st.st_atime + 10, st.st_mtime + 10))  # 强制 mtime 变化
    assert pc.get_skeleton(TASK) is None
    assert pc.stats()["invalidated"]["reason"] == "external_process"


def test_invalidate_records_event(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    pc.put_skeleton(TASK, [{"op": "block_fill"}])
    r = pc.invalidate(reason="version_rebase verdict=test")
    assert r["ok"] is True and r["cleared"] == 1
    assert pc.stats()["invalidated"]["reason"] == "version_rebase verdict=test"


# ---------------------------------------------------------------- propose 快路径

@pytest.mark.usefixtures("_tmp_cache")
def test_propose_fast_path_skips_forward_and_is_shift_exact(monkeypatch):
    monkeypatch.setenv("MW_PROPOSE_BACKEND", "student")  # EV-ABLATE 后默认模板优先，此用例专测学生缓存快路径
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    rt = ps.get_runtime()
    orig = rt.greedy_decode
    calls = {"n": 0}

    def counted(task):
        calls["n"] += 1
        return orig(task)

    rt.greedy_decode = counted
    try:
        t1 = TASK
        t2 = {**TASK, "params": {**TASK["params"], "origin": [110, 7, -80]}}
        r1 = ps.propose(t1)
        r2 = ps.propose(t2)
        assert r1["via"] == "distilled_student"
        assert r2["via"] == "cache_skeleton"
        assert r2["cache"]["shape_key_hits"] == 1
        assert calls["n"] == 1  # 第二次前向被缓存跳过
        # 平移等价：除 origin 派生坐标与 scene_commit.name 外全等（EV-CACHE-1 语义）
        shift = [b - a for a, b in zip(t1["params"]["origin"], t2["params"]["origin"])]
        assert len(r1["plan"]) == len(r2["plan"])
        for oa, ob in zip(r1["plan"], r2["plan"]):
            assert {k: v for k, v in oa.items() if k not in ("name", "origin")} == \
                   {k: v for k, v in ob.items() if k not in ("name", "origin")}
            if "origin" in oa:
                assert [x + s for x, s in zip(oa["origin"], shift)] == ob["origin"]
    finally:
        rt.greedy_decode = orig


@pytest.mark.usefixtures("_tmp_cache")
def test_cache_hit_feedback_ledgers_separate_arm(tmp_path, monkeypatch):
    """缓存命中的奖励归 cache_hit（ledger-only），select 永不推荐它。"""
    monkeypatch.setenv("MW_PROPOSE_BACKEND", "student")
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "fb.jsonl")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "prop.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade.json")
    rl._CASCADE = None
    try:
        t1 = TASK
        t2 = {**TASK, "params": {**TASK["params"], "origin": [50, 7, 50]}}
        r1 = ps.propose(t1)
        r2 = ps.propose(t2)  # 形状命中
        assert r2["via"] == "cache_skeleton"
        ret = ps.record_feedback(r2["proposal_id"], accepted=True, verified=True,
                                 note="cache hit verified")
        assert ret["arm"] == "cache_hit"
        recs = [json.loads(l) for l in
                (tmp_path / "fb.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        assert recs[-1]["arm"] == "cache_hit" and recs[-1]["via"] == "cache_skeleton"
        # ledger-only：计数可见，但 select 永不推荐
        st = rl.cascade_stats()
        assert st["arms"].get("cache_hit") == 1
        sel = rl.cascade_select(t1)
        assert sel["arm"] in rl.CASCADE_ARMS
    finally:
        rl._CASCADE = None


# ---------------------------------------------------------------- 教师 few-shot 范例库

def test_put_stores_example_task_and_exemplars_rank_by_similarity(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    near = {"task": "wall", "params": {"origin": [9, 8, 9], "axis": "x", "length": 5,
                                       "height": 3, "thickness": 1, "blockid": 605}}
    far = {"task": "tower", "params": {"origin": [0, 7, 0], "height": 6, "blockid": 410}}
    pc.put_skeleton(TASK, [{"op": "block_fill", "id": "wall"}])
    pc.put_skeleton(far, [{"op": "block_fill", "id": "tower"}])
    ex = pc.exemplars(near, k=2)
    assert len(ex) == 2
    assert ex[0]["task"]["task"] == "wall"          # 同类型+参数接近 → 排第一
    assert ex[0]["score"] > ex[1]["score"]
    assert ex[0]["origin_src"] == "plan_cache"
    assert ex[0]["skeleton"] == [{"op": "block_fill", "id": "wall"}]


def test_task_similarity_origin_free_and_deterministic():
    a = TASK
    b = {**TASK, "params": {**TASK["params"], "origin": [500, 20, -500]}}
    assert pc.task_similarity(a, b) == pc.task_similarity(a, b)  # 确定性
    assert pc.task_similarity(a, b) >= 4.5  # 类型 2 + 键 Jaccard 1 + blockid 0.5 + 数值接近 1
    c = {"task": "tower", "params": {"height": 9, "blockid": 1}}
    assert pc.task_similarity(a, c) < 2.5


def test_exemplars_skips_legacy_entries_without_example_task(_tmp_cache, monkeypatch):
    monkeypatch.setattr(pc, "student_hash", lambda: "S1")
    pc.put_skeleton(TASK, [{"op": "block_fill"}])
    # 人为降级为旧 schema（无 example_task）
    st = pc._state()
    for ent in st.doc["entries"].values():
        ent.pop("example_task")
    assert pc.exemplars(TASK, k=3) == []


def test_exemplars_rejects_bad_task_loudly(_tmp_cache):
    with pytest.raises(ValueError):
        pc.exemplars({"params": {}})
