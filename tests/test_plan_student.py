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
from minworld_mcp import plan_cache as pc

TRAIN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "training"
DS_PATH = TRAIN_DIR / "plans_dataset.jsonl"


@pytest.fixture(autouse=True)
def _isolate_plan_cache(tmp_path, monkeypatch):
    """plan_cache 指向 tmp：磁盘持久缓存不得跨 pytest 运行污染 via 断言。"""
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "plan_cache.json")
    pc._reset()
    yield
    pc._reset()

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
def test_propose_matches_gold_for_all_five_task_types(monkeypatch):
    monkeypatch.setenv("MW_PROPOSE_BACKEND", "student")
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


# --------------------------------------------- 反馈 schema v2 + 级联路由（D2）

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from minworld_mcp import route_learner as rl


@pytest.fixture()
def v2(monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "student_feedback.jsonl")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "student_proposals.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade_router.json")
    rl._CASCADE = None
    yield tmp_path
    rl._CASCADE = None


def test_propose_registers_proposal_for_feedback_lookup(v2):
    s = _pick(_load_samples(), "wall")
    r = ps.propose(s["task"])
    prop = ps._load_proposal(r["proposal_id"])
    assert prop["task"] == s["task"]
    assert "router" in r  # 级联路由建议随提案返回


def test_reward_table_student_first(v2):
    pid = "p1"
    assert ps.record_feedback(pid, accepted=True)["reward"] == 0.0  # verified=None 不可观察
    assert ps.record_feedback("p2", accepted=True, verified=True)["reward"] == 1.0
    assert ps.record_feedback("p3", accepted=True, verified=False)["reward"] == -1.0


def test_reward_table_teacher_direct(v2):
    # 有用教师调用：agr=False, verified=True → +(1-τ)/τ = +1.0（τ=0.5）
    r1 = ps.record_feedback("p1", accepted=False, teacher_plan=[{"op": "lua", "code": "x"}],
                            verified=True)
    assert r1["reward"] == pytest.approx(1.0) and r1["arm"] == "teacher_direct"
    # 多余调用：教师产出与学生提案一致 → agr=True → -1.0
    s = _pick(_load_samples(), "platform")
    r = ps.propose(s["task"])
    r2 = ps.record_feedback(r["proposal_id"], accepted=False, teacher_plan=r["plan"])
    assert r2["agr"] is True and r2["reward"] == -1.0
    # 教师产出回读失败 → -1.0
    r3 = ps.record_feedback("p3", accepted=False,
                            teacher_plan=[{"op": "lua", "code": "y"}], verified=False)
    assert r3["reward"] == -1.0
    # 教师被调用但无 plan（乐观默认，同论文）→ +(1-τ)/τ
    r4 = ps.record_feedback("p4", accepted=False)
    assert r4["reward"] == pytest.approx(1.0)


def test_two_stage_feedback_merges_decision_then_verification(v2):
    s = _pick(_load_samples(), "wall")
    r = ps.propose(s["task"])
    pid = r["proposal_id"]
    stage1 = ps.record_feedback(pid, accepted=True)  # 决策阶段
    assert stage1["reward"] == 0.0
    stage2 = ps.record_feedback(pid, verified=True)  # 验证阶段（accepted 从登记取回）
    assert stage2["recorded"] and stage2["reward"] == 1.0 and stage2["arm"] == "student_first"
    st = ps.stats()
    assert st["by_arm"]["student_first"]["verified_true"] == 1


def test_tau_knob_scales_teacher_reward(v2):
    r = ps.record_feedback("p1", accepted=False, teacher_plan=[{"op": "lua", "code": "z"}],
                           tau=0.25)
    assert r["reward"] == pytest.approx((1 - 0.25) / 0.25)  # τ 越小教师调用越被鼓励


def test_feedback_v2_feeds_cascade_router(v2):
    pid = "p9"
    ps.record_feedback(pid, accepted=True, verified=True)
    arms = rl.cascade_stats()["arms"]
    assert arms["student_first"] == 1
    st = ps.stats()
    assert st["by_arm"]["student_first"]["mean_reward"] == 1.0


def test_stats_v2_backward_compatible_with_v1_lines(v2):
    f = v2 / "student_feedback.jsonl"
    f.write_text('{"ts":1,"proposal_id":"old1","accepted":true,"note":"v1 schema"}\n',
                 encoding="utf-8")
    st = ps.stats()
    assert st["feedback_records"] == 1 and st["accepted"] == 1
    assert st["by_arm"] == {}  # 旧行无 arm 字段，分臂统计安全跳过
    assert st["mean_reward"] is None


# ------------------------------------------- 语义面扩展（8 类任务，EV-SEM-V2）

def test_propose_new_types_exact_match(_weights_ready):
    # 新增三类：实心箱 / 单柱塔 / 阶梯行——全量 480 对金标已单独冒烟，这里锁回归
    for ttype in ("box_fill", "tower", "stair_row"):
        s = _pick(_load_samples(), ttype)
        r = ps.propose(s["task"])
        assert NORM(r["plan"]) == NORM(s["plan"]), ttype


def test_compose_step_dims_ascending(_weights_ready):
    # stair_row 骨架重复 step token → 组合引擎按序还原 dims=[1, i+1, 1]
    s = next(x for x in _load_samples() if x["task"]["task"] == "stair_row"
             and x["task"]["params"]["count"] >= 4)
    r = ps.propose(s["task"])
    steps = [o for o in r["plan"] if o["op"] == "block_fill" and o["id"].startswith("step")]
    assert len(steps) == s["task"]["params"]["count"]
    for i, st in enumerate(steps):
        assert st["dims"] == [1, i + 1, 1]
        assert st["origin"][0] == s["task"]["params"]["origin"][0] + i * s["task"]["params"]["gap"]
    # verify 包围盒由前置 fill 聚合（无需特判）
    v = [o for o in r["plan"] if o["op"] == "verify_blocks"][0]
    assert v["dims"][1] == len(steps)


def test_compose_box_and_tower_single_fill(_weights_ready):
    s = _pick(_load_samples(), "box_fill")
    r = ps.propose(s["task"])
    fill = [o for o in r["plan"] if o["op"] == "block_fill"][0]
    p = s["task"]["params"]
    assert fill["dims"] == [p["dx"], p["dy"], p["dz"]] and fill["id"] == "box"
    s2 = _pick(_load_samples(), "tower")
    fill2 = [o for o in ps.propose(s2["task"])["plan"] if o["op"] == "block_fill"][0]
    assert fill2["dims"] == [1, s2["task"]["params"]["height"], 1] and fill2["id"] == "tower"


def test_shell_box_verify_uses_shaped_semantics_with_union_count():
    """EV-TAB2-FINDINGS-2（教师补样抓出）：空心盒壳 bbox 内部是空腔，实心语义会把合法空格
    判失配；且 6 个壳面在棱角重叠 → expect_count 必须是并集格数（非 sum 乘积）。"""
    skel = [{"op": "block_fill", "id": oid, "args": ["origin", "dims", "blockid", "id"]}
            for oid in ("floor", "roof", "wall_n", "wall_s", "wall_w", "wall_e")]
    skel += [{"op": "verify_blocks", "id": None, "args": ["origin", "dims", "expect_blockid"]},
             {"op": "scene_commit", "id": None, "args": ["name"]}]
    r = ps.compose_plan({"task": "shell_box",
                         "params": {"origin": [-10, 7, -10], "dx": 4, "dy": 3, "dz": 4,
                                    "blockid": 410}}, skel)
    v = [o for o in r if o["op"] == "verify_blocks"][0]
    assert v["dims"] == [4, 3, 4] and v["allow_empty"] is True
    assert v["expect_count"] == 4 * 3 * 4 - 2 * 1 * 2 == 44   # 并集 44（sum 会算成 72）
    assert v["sample_rate"] == 1.0                              # vol 48 ≤ 512 → 全量
    assert r[-1]["op"] == "scene_commit"


def test_scene_commit_name_deterministic_across_processes():
    """EV-TAB2-DET：scene_commit.name 曾用内置 hash()（每进程随机盐）→ plan_id 跨进程漂移，
    幂等账本/评测金标不可复现。同 task 不同 PYTHONHASHSEED 必须生成同一 name。"""
    import os
    import subprocess
    import sys

    code = (
        "import json\n"
        "from minworld_mcp import plan_student as ps\n"
        "skel = [{'op': 'block_fill', 'id': 'tower', 'args': ['origin', 'dims', 'blockid', 'id']},"
        " {'op': 'scene_commit', 'id': None, 'args': ['name']}]\n"
        "r = ps.compose_plan({'task': 'tower', 'params': {'origin': [0, 0, 0], 'height': 3, 'blockid': 410}}, skel)\n"
        "print(json.dumps(r[-1]['name']))"
    )
    repo = Path(__file__).resolve().parents[1]
    outs = set()
    for seed in ("1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(repo))
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=str(repo), env=env, timeout=60)
        assert res.returncode == 0, res.stderr
        outs.add(res.stdout.strip())
    assert len(outs) == 1
