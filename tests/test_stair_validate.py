# -*- coding: utf-8 -*-
"""EV-STAIR-VALIDATE 回归：封闭词表参数校验 + 骨架一致性护栏（终考考生案例）。"""
import pytest

from minworld_mcp import plan_student as ps


def _skel_steps(n: int):
    """n 个 step 节点的合法骨架（与 tokens_to_skeleton 产物同构）。"""
    return [{"op": "block_fill", "id": "step", "args": ["origin", "dims", "blockid", "id"]}
            for _ in range(n)]


def test_unknown_param_keys_loudly_rejected_with_alias_hint():
    # 考生终考原错调用：steps/step_gap/height 被静默忽略 → 退化 tower 单柱
    with pytest.raises(ValueError) as ei:
        ps.propose({"task": "stair_row",
                    "params": {"origin": [40, 7, 40], "axis": "x", "steps": 3,
                               "step_gap": 1, "height": 3, "blockid": 410}})
    msg = str(ei.value)
    assert "step_gap→gap" in msg and "steps→count" in msg
    assert "合法参数" in msg and "count" in msg


def test_missing_required_params_rejected():
    with pytest.raises(ValueError) as ei:
        ps.propose({"task": "stair_row", "params": {"origin": [40, 7, 40], "count": 3}})
    assert "缺必填参数" in str(ei.value) and "gap" in str(ei.value)


def test_unknown_task_type_rejected():
    with pytest.raises(ValueError):
        ps.propose({"task": "stairs", "params": {"origin": [0, 0, 0], "count": 3, "gap": 1}})


def test_valid_stair_row_still_works():
    r = ps.propose({"task": "stair_row",
                    "params": {"origin": [40, 7, 40], "count": 3, "gap": 1, "blockid": 410}})
    fills = [o for o in r["plan"] if o["op"] == "block_fill"]
    assert len(fills) == 3
    assert [f["dims"] for f in fills] == [[1, 1, 1], [1, 2, 1], [1, 3, 1]]
    assert [f["origin"] for f in fills] == [[40, 7, 40], [41, 7, 40], [42, 7, 40]]


def test_skeleton_count_guardrail_loudly_rejects():
    # 网络长序列退化：count=8 解码出 9 个 step（实锤案例）→ 必须 loudly 拒绝而非静默产 9 级错阶梯
    with pytest.raises(ValueError) as ei:
        ps.compose_plan({"task": "stair_row",
                         "params": {"origin": [40, 7, 40], "count": 8, "gap": 1, "blockid": 410}},
                        _skel_steps(9))
    assert "骨架一致性护栏" in str(ei.value) and "9" in str(ei.value)


def test_skeleton_type_mismatch_rejected():
    # stair_row 骨架混入 pillar 节点
    skel = _skel_steps(2) + [{"op": "block_fill", "id": "pillar",
                              "args": ["origin", "dims", "blockid", "id"]}]
    with pytest.raises(ValueError):
        ps.compose_plan({"task": "stair_row",
                         "params": {"origin": [0, 0, 0], "count": 3, "gap": 1}}, skel)
    with pytest.raises(ValueError):
        ps.compose_plan({"task": "tower",
                         "params": {"origin": [0, 0, 0], "height": 3, "blockid": 410}},
                        _skel_steps(1))


def test_bad_cached_skeleton_self_heals(monkeypatch):
    from minworld_mcp import plan_cache as pc
    monkeypatch.setenv("MW_PROPOSE_BACKEND", "student")  # 缓存自愈属学生后端路径
    monkeypatch.setattr(ps.plan_cache, "get_skeleton",
                        lambda task: (_skel_steps(9), {"shape_key_hits": 1}))
    dropped = []
    monkeypatch.setattr(ps.plan_cache, "drop_skeleton", lambda task: dropped.append(task) or True)
    with pytest.raises(ValueError):
        ps.propose({"task": "stair_row",
                    "params": {"origin": [40, 7, 40], "count": 8, "gap": 1, "blockid": 410}})
    assert len(dropped) == 1  # 坏缓存条目被清除


def test_pillar_row_verify_bbox_span_is_count_minus_1_gap_plus_1():
    """EV-TAB-2 教师审出：pillar_row verify bbox 曾硬编码 gap*count 多 1 列空列，
    正确跨距 = (count-1)*gap + 1（与 fills 几何及 stair_row 的 _bbox 一致）。"""
    skel = ([{"op": "block_fill", "id": "pillar", "args": ["origin", "dims", "blockid", "id"]}
             for _ in range(3)]
            + [{"op": "verify_blocks", "id": None, "args": ["origin", "dims", "expect_blockid"]},
               {"op": "scene_commit", "id": None, "args": ["name"]}])
    r = ps.compose_plan({"task": "pillar_row",
                         "params": {"origin": [-68, 7, -142], "count": 3, "gap": 2,
                                    "height": 3, "blockid": 605}}, skel)
    fills = [o for o in r if o["op"] == "block_fill"]
    assert [f["origin"] for f in fills] == [[-68, 7, -142], [-66, 7, -142], [-64, 7, -142]]
    v = [o for o in r if o["op"] == "verify_blocks"][0]
    assert v["dims"] == [5, 3, 1]          # 教师给出 [5,3,1]；旧代码给 [6,3,1]
    assert v["expect_count"] == 9 and v["allow_empty"] is True and v["sample_rate"] == 1.0
