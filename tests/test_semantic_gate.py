# -*- coding: utf-8 -*-
"""EV-EXAM-2 语义层强门控测试：批量原语操作 ≥8 格拒绝并指引语义层。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from minworld_mcp import server
from minworld_mcp import native_ops


def _tool_json(out) -> dict:
    return json.loads(out.content[0].text)


def test_gate_blocks_8plus_place():
    blocks = [{"x": x, "y": 7, "z": 30, "blockid": 605} for x in range(30, 38)]
    assert len(blocks) == 8
    out = _tool_json(server.mw_block_place_blocks(blocks=blocks))
    assert out["ok"] is False
    assert out["error"]["code"] == "SEMANTIC_LAYER_REQUIRED"
    assert "mw_plan_student" in out["error"]["message"]
    assert out["semantic_redirect"]["canonical_shapes"]


def test_gate_allows_7_blocks(monkeypatch):
    blocks = [{"x": x, "y": 7, "z": 30} for x in range(30, 37)]
    monkeypatch.setattr(native_ops, "place_blocks",
                        lambda **kw: {"ok": True, "done": 7, "failed": 0})
    out = _tool_json(server.mw_block_place_blocks(blocks=blocks))
    assert out["ok"] is True and out["done"] == 7


def test_gate_counts_box_volume(monkeypatch):
    # box 2×2×2=8 格 → 触发门控
    monkeypatch.setattr(native_ops, "place_blocks",
                        lambda **kw: {"ok": True, "done": 8, "failed": 0})
    out = _tool_json(server.mw_block_place_blocks(
        box={"x1": 0, "x2": 1, "y1": 7, "y2": 8, "z1": 0, "z2": 1}))
    assert out["error"]["code"] == "SEMANTIC_LAYER_REQUIRED"
    # 3×2×2=12 同理（反向坐标）
    out2 = _tool_json(server.mw_block_place_blocks(
        box={"x1": 2, "x2": 0, "y1": 7, "y2": 8, "z1": 0, "z2": 1}))
    assert out2["error"]["code"] == "SEMANTIC_LAYER_REQUIRED"


def test_gate_remove_8plus_requires_semantic():
    blocks = [{"x": x, "y": 7, "z": 30} for x in range(30, 38)]
    out = _tool_json(server.mw_block_remove_blocks(blocks=blocks, confirm=True))
    assert out["error"]["code"] == "SEMANTIC_LAYER_REQUIRED"
    assert "cleanup_region" in out["error"]["message"]


def test_gate_remove_7_ok(monkeypatch):
    blocks = [{"x": x, "y": 7, "z": 30} for x in range(30, 37)]
    monkeypatch.setattr(native_ops, "block_remove",
                        lambda **kw: {"ok": True, "done": 7, "failed": 0})
    out = _tool_json(server.mw_block_remove_blocks(blocks=blocks, confirm=True))
    assert out["ok"] is True


def test_engine_bulk_write_not_gated(monkeypatch):
    """引擎批量写走内部 dispatch，不经工具包装层——门控不得影响 mw_plan 批量执行。"""
    from minworld_mcp import plans
    # 引擎的 block_fill 展开批量写直接进后端调度，这里只验证门控函数不被引擎路径调用
    called = {"n": 0}
    real = server._gate_semantic

    def counting(*a, **kw):
        called["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(server, "_gate_semantic", counting)
    ops = [{"op": "block_fill", "origin": [0, 7, 0], "dims": [10, 2, 10], "blockid": 605}]
    dry = plans.dry_run(ops)  # 干跑路径绝不触发门控
    assert dry["ok"] is True
    assert called["n"] == 0


# ------------------------------------- EV-EXAM-3 跟进：门控消息精确词表 + propose ok 标志修复

@pytest.fixture()
def exam_fx(monkeypatch, tmp_path):
    from minworld_mcp import plan_student as ps
    from minworld_mcp import replay
    from minworld_mcp import plan_cache as pc
    from minworld_mcp import route_learner as rl
    monkeypatch.setattr(ps, "FEEDBACK_PATH", tmp_path / "fb.jsonl")
    monkeypatch.setattr(ps, "PROPOSALS_PATH", tmp_path / "prop.jsonl")
    monkeypatch.setattr(rl, "CASCADE_STATE_PATH", tmp_path / "cascade.json")
    monkeypatch.setattr(replay, "REPLAY_PATH", tmp_path / "replay.jsonl")
    monkeypatch.setattr(pc, "CACHE_PATH", tmp_path / "cache.json")
    pc._reset()
    rl._CASCADE = None
    yield tmp_path
    pc._reset()
    rl._CASCADE = None


def test_gate_message_uses_exact_vocab_names():
    blocks = [{"x": x, "y": 7, "z": 30} for x in range(30, 38)]
    out = _tool_json(server.mw_block_place_blocks(blocks=blocks))
    msg = out["error"]["message"]
    for name in ("wall", "stair_row", "cleanup_region", "pillar_row"):
        assert name in msg, name  # 考生曾盲试 stairs/stair 全失败——必须给精确词表名


def test_propose_success_not_flagged_as_error(exam_fx):
    """EV-EXAM-3 发现：propose 返回体无 ok 键 → 成功提案被 is_error 逻辑误标失败。"""
    s = {"task": "wall", "params": {"origin": [30, 7, 30], "axis": "x", "length": 8,
                                    "height": 3, "thickness": 1, "blockid": 605}}
    res = server.mw_plan_student(task_type="wall", params=s["params"])
    assert res.isError is not True  # 客户端不再看到假错误标志
    out = _tool_json(res)
    assert out["ok"] is True and out["via"] in ("template_skeleton", "distilled_student")


def test_wall_missing_axis_loudly_rejected(exam_fx):
    """缺 axis 曾静默按 z 处理（朝向完全不同且无告警）→ 现在 loudly 拒绝。"""
    res = server.mw_plan_student(task_type="wall", params={
        "origin": [30, 7, 30], "length": 8, "height": 3, "thickness": 1, "blockid": 605})
    out = _tool_json(res)
    assert out["ok"] is False and out["error"]["code"] == "STUDENT_COMPOSE_ERROR"
    assert "axis" in out["error"]["message"]
