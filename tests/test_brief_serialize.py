# -*- coding: utf-8 -*-
"""EV-BRIEF-HANG 回归：任何工具的 structuredContent 必须严格 JSON 可序列化。

背景：build_semantics 曾在 params 里放裸 type 对象（int/str 类本身），
json.dumps(default=str) 只兜底 text 预览；FastMCP 对 structuredContent 走
pydantic 严格序列化 → PydanticSerializationError 被响应任务吞掉 → 客户端
收不到任何响应、无限挂起（审计却 ok=True）。
"""
import json

from minworld_mcp import brief
from minworld_mcp.server import _respond, _sanitize_json


def test_build_brief_strict_json_serializable():
    data = brief.build_brief()
    # 严格序列化：无 default 兜底，失败即复现挂死根因
    s = json.dumps(data, ensure_ascii=False)
    assert isinstance(s, str) and len(s) > 0


def test_respond_result_strict_json_serializable():
    res = _respond("mw_brief", brief.build_brief())
    assert json.dumps(res.structuredContent, ensure_ascii=False)  # type: ignore[attr-defined]
    assert json.dumps({"t": [c.model_dump() for c in res.content]}, ensure_ascii=False)


def test_sanitize_json_converts_poison_leaves():
    poisoned = {"a": int, "b": [str, float], "c": {"d": dict}, "e": (1, 2), "f": {1, 2}}
    clean = _sanitize_json(poisoned)
    json.dumps(clean, ensure_ascii=False)  # 必须不抛
    assert clean["a"] == "int"
    assert clean["b"] == ["str", "float"]
    assert clean["c"] == {"d": "dict"}
    assert clean["e"] == [1, 2]


def test_sanitize_json_preserves_native_types():
    native = {"ok": True, "n": 3, "f": 1.5, "s": "x", "l": [1, "a"], "n2": None,
              "nested": {"deep": [{"k": 2}]}}
    assert _sanitize_json(native) == native
