# -*- coding: utf-8 -*-
"""EV-NL-PARSE：中文意图正规化基线（自然语言 → 封闭词表任务描述符）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from minworld_mcp import nl_parse
from minworld_mcp import server


def _tool_json(out) -> dict:
    return json.loads(out.content[0].text)


@pytest.mark.parametrize("text,expected", [
    ("在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410",
     {"task": "stair_row", "params": {"origin": [40, 7, 40], "count": 3, "gap": 2, "blockid": 410}}),
    ("在 (0,7,0) 沿 x 轴建一堵长 8 高 3 厚 1 的墙，方块 605",
     {"task": "wall", "params": {"origin": [0, 7, 0], "axis": "x", "length": 8, "height": 3,
                                 "thickness": 1, "blockid": 605}}),
    ("从 (10,7,10) 清理 6x2x6 的区域",
     {"task": "cleanup_region", "params": {"origin": [10, 7, 10], "dx": 6, "dy": 2, "dz": 6}}),
    ("在 (-149,7,-149) 铺 6x6 的平台，方块 605",
     {"task": "platform", "params": {"origin": [-149, 7, -149], "dx": 6, "dz": 6, "blockid": 605}}),
    ("在 (0,7,0) 建一个 4x3x4 的空心盒子，方块 410",
     {"task": "shell_box", "params": {"origin": [0, 7, 0], "dx": 4, "dy": 3, "dz": 4, "blockid": 410}}),
    ("在 (0,7,0) 放一个 3x2x3 的实心方块堆，方块 410",
     {"task": "box_fill", "params": {"origin": [0, 7, 0], "dx": 3, "dy": 2, "dz": 3, "blockid": 410}}),
    ("在 (0,7,0) 立一根高 5 的塔，方块 605",
     {"task": "tower", "params": {"origin": [0, 7, 0], "height": 5, "blockid": 605}}),
    ("从 (0,7,0) 沿 x 方向排 4 根柱子，间隔 3，高 5，方块 605",
     {"task": "pillar_row", "params": {"origin": [0, 7, 0], "count": 4, "gap": 3,
                                       "height": 5, "blockid": 605}}),
])
def test_parse_natural_language_forms(text, expected):
    got = nl_parse.parse_request(text)
    assert got["task"] == expected["task"]
    assert got["params"] == expected["params"]


def test_parse_exam_phrasing_regression():
    """终考考生的真实说法（原：steps/step_gap 未知键被静默忽略→退化 tower 单柱）。"""
    got = nl_parse.parse_request("在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410")
    assert got == {"task": "stair_row",
                   "params": {"origin": [40, 7, 40], "count": 3, "gap": 2, "blockid": 410}}


def test_parse_alias_keys_normalized():
    got = nl_parse.parse_request("", params={"origin": [40, 7, 40], "steps": 3, "step_gap": 2,
                                             "blockid": 410}, task_type="stair_row")
    assert got["params"] == {"origin": [40, 7, 40], "count": 3, "gap": 2, "blockid": 410}


def test_parse_missing_params_loudly():
    with pytest.raises(ValueError) as ei:
        nl_parse.parse_request("在 (0,7,0) 建一堵墙")
    msg = str(ei.value)
    assert "缺必填参数" in msg and "length" in msg


def test_parse_wall_axis_required():
    with pytest.raises(ValueError) as ei:
        nl_parse.parse_request("在 (0,7,0) 建一堵长 8 高 3 厚 1 的墙，方块 605")
    assert "axis" in str(ei.value)


def test_parse_unknown_text_rejected():
    with pytest.raises(ValueError) as ei:
        nl_parse.parse_request("帮我做个城堡")
    assert "无法从文本识别任务类型" in str(ei.value)


def test_parse_server_mode_and_ask_mode():
    out = _tool_json(server.mw_plan_student(mode="parse",
                                            text="在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410"))
    assert out["ok"] is True
    assert out["task"]["task"] == "stair_row"
    assert out["task"]["params"] == {"origin": [40, 7, 40], "count": 3, "gap": 2, "blockid": 410}

    npz = Path(__file__).resolve().parents[1] / "runtime" / "training" / "plan_student.npz"
    if not npz.exists():
        pytest.skip("学生权重未生成")
    ask = _tool_json(server.mw_plan_student(mode="ask", text="在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410"))
    assert ask["ok"] is True and ask["task"]["task"] == "stair_row"
    assert ask["plan"] and ask["plan"][0]["op"] == "block_fill"
    assert ask["via"] in ("template_skeleton", "distilled_student", "cache_skeleton")

    bad = _tool_json(server.mw_plan_student(mode="parse", text="帮我做个城堡"))
    assert bad["ok"] is False and bad["error"]["code"] == "PARSE_FAILED"
