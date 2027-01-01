"""D1 蒸馏学生（plan_student.py）测试：numpy 前向与 torch 训练侧对齐、
组合引擎填槽正确性（对数据集金标）、封闭词表 loudly 拒绝、反馈账本。

依赖 runtime/training/plan_student.npz + student_vocab.json（训练脚本产物，
随仓库提交；缺失时相关用例 skip 并提示先跑 tools/train_plan_proposer.py）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from minworld_mcp import plan_student as ps
from minworld_mcp import plans

TRAIN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "training"
DS_PATH = TRAIN_DIR / "plans_dataset.jsonl"

# scene_commit 的 name 是装饰性哈希，对比时剔除
NORM = lambda ops: [{k: v for k, v in o.items()
                     if not (o["op"] == "scene_commit" and k == "name")} for o in ops]


def _load_samples() -> list[dict]:
    return [json.loads(l) for l in DS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]


def _pick(samples: list[dict], ttype: str, pred=None) -> dict:
    for s in samples:
        if s["task"]["task"] == ttype and (pred is None or pred(s)):
            return s
    raise AssertionError(f"数据集中找不到任务类型 {ttype}")


@pytest.fixture()
def _weights_ready():
    if not (TRAIN_DIR / "plan_student.npz").exists():
        pytest.skip("学生权重未生成：先跑 tools/train_plan_proposer.py")


@pytest.mark.usefixtures("_weights_ready")
def test_info_reports_loaded_runtime():
    info = ps.info()
    assert info["loaded"] is True
    assert info["val_exact_match"] == pytest.approx(1.0)
    assert info["dec_tokens"] > 20
    assert 100_000 < info["params"] < 1_000_000  # 小模型量级
    assert info["npz"].endswith("plan_student.npz")


@pytest.mark.usefixtures("_weights_ready")
def test_propose_matches_gold_for_all_five_task_types():
    samples = _load_samples()
    picked = [_pick(samples, t) for t in
              ["wall", "platform", "shell_box", "pillar_row", "cleanup_region"]]
    for s in picked:
        r = ps.propose(s["task"])
        assert r["via"] == "distilled_student"
        assert NORM(r["plan"]) == NORM(s["plan"]), f"任务类型 {s['task']['task']} 与金标不一致"


@pytest.mark.usefixtures("_weights_ready")
def test_propose_full_dataset_exact_match():
    """全量 300 样本端到端：numpy 前向 → 骨架 → 组合 → 与金标逐字段一致。"""
    samples = _load_samples()
    miss = [s["task"]["task"] for s in samples
            if NORM(ps.propose(s["task"])["plan"]) != NORM(s["plan"])]
    assert not miss, f"{len(miss)} 个样本与金标不一致: {miss[:5]}"


@pytest.mark.usefixtures("_weights_ready")
def test_pillar_row_max_count_not_truncated():
    """回归：MAX_LEN=44 时代 count=8 的 pillar_row 金标被截断导致提案缺列。"""
    samples = _load_samples()
    s = _pick(samples, "pillar_row", pred=lambda s: s["task"]["params"]["count"] == 8)
    r = ps.propose(s["task"])
    fills = [o for o in r["plan"] if o["op"] == "block_fill"]
    assert len(fills) == 8
    assert NORM(r["plan"]) == NORM(s["plan"])


@pytest.mark.usefixtures("_weights_ready")
def test_propose_passes_registry_validation_and_dry_run():
    samples = _load_samples()
    s = _pick(samples, "shell_box")
    r = ps.propose(s["task"])
    # propose 内部已过 validate_ops+dry_run；此处复核结构完整性
    validated = plans.validate_ops(r["plan"])
    cost = plans.dry_run(validated)
    assert cost["ok"] is True and cost["rtt_count"] >= 1
    assert r["gate"] == "execution_requires_mw_plan_confirm"


@pytest.mark.usefixtures("_weights_ready")
def test_out_of_distribution_task_rejected_loudly():
    """封闭词表强制：训练分布外任务类型 loudly 拒绝，绝不静默编造。"""
    with pytest.raises(ValueError):
        ps.propose({"task": "bridge", "params": {"origin": [0, 20, 0]}})


@pytest.mark.usefixtures("_weights_ready")
def test_unknown_id_literal_rejected_in_compose():
    rt = ps.get_runtime()
    skeleton = [{"op": "block_fill", "args": ["origin", "dims", "blockid", "id"],
                 "id": "spaceship"}]
    with pytest.raises(ValueError, match="封闭词表"):
        ps.compose_plan({"task": "wall",
                         "params": {"origin": [0, 20, 0], "axis": "x", "length": 4,
                                    "height": 2, "thickness": 1, "blockid": 112}},
                        skeleton)


def test_feedback_ledger_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "student_feedback.jsonl")
    s1 = ps.record_feedback("abc123", True, note="云端确认执行")
    s2 = ps.record_feedback("def456", False, note="草案参数超范围")
    assert s1["feedback_records"] == 1 and s1["acceptance_rate"] == 1.0
    assert s2["feedback_records"] == 2 and s2["acceptance_rate"] == 0.5
    assert s2["accepted"] == 1
    lines = (tmp_path / "student_feedback.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["proposal_id"] == "abc123"


def test_stats_empty_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "missing.jsonl")
    st = ps.stats()
    assert st == {"feedback_records": 0, "accepted": 0, "acceptance_rate": None}


def test_stats_tolerates_malformed_lines(tmp_path, monkeypatch):
    f = tmp_path / "student_feedback.jsonl"
    f.write_text('{"ts":1,"proposal_id":"ok1","accepted":true}\nbroken{\n'
                 '{"ts":2,"proposal_id":"ok2","accepted":false}\n', encoding="utf-8")
    monkeypatch.setattr(ps, "FEEDBACK_PATH", f)
    st = ps.stats()
    assert st["feedback_records"] == 2 and st["acceptance_rate"] == 0.5
