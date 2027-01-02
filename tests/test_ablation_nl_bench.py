# -*- coding: utf-8 -*-
"""EV-NL-BENCH + EV-ABLATE 测试：
- 10 条中文建房基准全部能解析成期望描述符（端到端 mode=parse）；
- template_skeleton 覆盖 8 类型、非法 count/未知类型 loudly 拒绝；
- 有学生权重时：480 数据集 + 10 基准上 模板骨架 ≡ 学生骨架，且模板计划全量通过 validate_ops+dry_run。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from minworld_mcp import nl_parse, plan_cache as pc, plan_student as ps, plans

REPO = Path(__file__).resolve().parents[1]
TRAIN_DIR = REPO / "runtime" / "training"
DS_PATH = TRAIN_DIR / "plans_dataset.jsonl"
BENCH_PATH = REPO / "tools" / "nl_bench10.json"


def _bench() -> list[dict]:
    return json.loads(BENCH_PATH.read_text(encoding="utf-8"))["items"]


@pytest.mark.parametrize("item", _bench(), ids=lambda it: f"{it['id']:02d}-{it['expected']['task']}")
def test_nl_bench10_parse_matches_expected(item):
    got = nl_parse.parse_request(item["text"])
    assert got["task"] == item["expected"]["task"]
    assert got["params"] == item["expected"]["params"]


def test_nl_bench10_covers_all_eight_types():
    assert {it["expected"]["task"] for it in _bench()} == set(ps.TASK_TYPES)


def test_template_skeleton_rejects_bad_count_and_unknown_type():
    with pytest.raises(ValueError):
        ps.template_skeleton({"task": "stair_row", "params": {"origin": [0, 0, 0], "count": 0,
                                                               "gap": 1, "blockid": 410}})
    with pytest.raises(ValueError):
        ps.template_skeleton({"task": "pillar_row", "params": {"origin": [0, 0, 0]}})
    with pytest.raises(ValueError):
        ps.template_skeleton({"task": "nope", "params": {}})


def test_template_skeleton_node_shapes_for_all_types():
    base = {"origin": [0, 7, 0], "blockid": 410}
    shapes = {
        "wall": {"axis": "x", "length": 5, "height": 3, "thickness": 1},
        "platform": {"dx": 4, "dz": 4},
        "shell_box": {"dx": 3, "dy": 3, "dz": 3},
        "cleanup_region": {"dx": 3, "dy": 3, "dz": 3},
        "box_fill": {"dx": 3, "dy": 2, "dz": 3},
        "tower": {"height": 4},
        "pillar_row": {"count": 3, "gap": 2, "height": 4},
        "stair_row": {"count": 2, "gap": 1},
    }
    for ttype, extra in shapes.items():
        sk = ps.template_skeleton({"task": ttype, "params": {**base, **extra}})
        assert all(n["op"] in ("block_fill", "verify_blocks", "scene_commit") for n in sk)
        assert sum(n["op"] == "verify_blocks" for n in sk) == 1
        vi = next(i for i, n in enumerate(sk) if n["op"] == "verify_blocks")
        assert vi >= len(sk) - 2  # verify 收尾（commit 若存在则在其后）
        assert all(n["op"] != "scene_commit" for n in sk[:vi])
        assert all(isinstance(n["id"], str) or n["id"] is None for n in sk)


@pytest.fixture(autouse=True)
def _isolate_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "plan_cache.json")
    pc._reset()
    yield
    pc._reset()


@pytest.mark.parametrize("suite", ["dataset", "bench"])
def test_template_skeleton_equals_student_skeleton(suite):
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    if suite == "dataset":
        if not DS_PATH.exists():
            pytest.skip("plans_dataset.jsonl 未生成：先跑 tools/gen_plan_dataset.py")
        tasks = [json.loads(l)["task"] for l in DS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    else:
        tasks = [it["expected"] for it in _bench()]
    rt = ps.get_runtime()
    for t in tasks:
        t = json.loads(json.dumps(t))
        sk_s = rt.tokens_to_skeleton(rt.greedy_decode(t))
        sk_t = ps.template_skeleton(t)
        assert sk_t == sk_s, f"骨架不一致: {t}"
        plan = ps.compose_plan(t, sk_t)
        plans.validate_ops(plan)
        plans.dry_run(plan)


def test_propose_defaults_to_template_backend(tmp_path, monkeypatch):
    """EV-ABLATE 后默认模板优先：不加载权重、不写形状缓存，via=template_skeleton。"""
    monkeypatch.delenv("MW_PROPOSE_BACKEND", raising=False)
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "prop.jsonl")
    task = {"task": "wall", "params": {"origin": [0, 7, 0], "axis": "x", "length": 5,
                                       "height": 3, "thickness": 1, "blockid": 410}}
    r = ps.propose(task)
    assert r["via"] == "template_skeleton"
    plans.validate_ops(r["plan"])
    plans.dry_run(r["plan"])
    assert (tmp_path / "prop.jsonl").exists()  # 提案登记保留（反馈回流闭环不断）


def test_propose_backend_env_student_restores_student_path(tmp_path, monkeypatch):
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")
    monkeypatch.setenv("MW_PROPOSE_BACKEND", "student")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "prop.jsonl")
    task = {"task": "tower", "params": {"origin": [0, 7, 0], "height": 4, "blockid": 410}}
    r = ps.propose(task)
    assert r["via"] in ("distilled_student", "cache_skeleton")
