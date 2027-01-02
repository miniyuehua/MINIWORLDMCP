# -*- coding: utf-8 -*-
"""中文意图正规化（EV-NL-PARSE）：自然语言/口语参数 → 封闭词表任务描述符（规则基线）。

定位：MCP 主链铁律「零自然语言」指的是语义来源（任务类型/op 事实在封闭词表与注册表），
但冷考实证考生天然说中文（「在(40,7,40)建 3 级阶梯，每级间隔 2」），直接用错键名
（steps/step_gap）被 loudly 拒绝后仍要自己翻译成 params。本模块提供一个**确定性规则基线**
把常见中文表述正规化成 {task, params}，再由 plan_student._validate_task 严格校验——
不引入任何外部模型/LLM，解析不出的部分 loudly 报缺参并列出合法键。

验收与用法（mw_plan_student mode="parse"/"ask"）：
  parse_request("在 (40,7,40) 建 3 级阶梯，每级间隔 2，方块 410")
      -> {"task": "stair_row", "params": {"origin": [40,7,40], "count": 3, "gap": 2, "blockid": 410}}
  parse_request("", params={"steps": 3, "step_gap": 2, ...}, task_type="stair_row")  # 别名键归一
解析失败（未知类型/缺必填）→ ValueError（消息含缺失键与合法键）；绝不静默补默认值。
"""
from __future__ import annotations

import re
from typing import Any

# 别名键 → 规范键（与 plan_student._KEY_ALIAS_HINTS 同源，另补口语/缩写）
_KEY_ALIASES = {
    "steps": "count", "step": "count", "step_gap": "gap", "level": "count",
    "levels": "count", "spacing": "gap", "tall": "height", "long": "length",
    "block": "blockid", "size": "count", "width": "dx", "depth": "dz",
    "x": "dx", "y": "dy", "z": "dz",
}

# 顺序敏感：先匹配更专指的（阶梯/壳/清理/实心/平台/塔），再柱，最后墙
_TYPE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("stair_row", ("阶梯", "台阶", "楼梯", "stair", "stairs")),
    ("shell_box", ("空心盒", "空心", "外壳", "壳体", "盒子", "shell", "hollow")),
    ("cleanup_region", ("清理", "清空", "清除", "拆掉", "拆除", "移除", "cleanup", "clean")),
    ("box_fill", ("实心", "方箱", "填充", "填满", "box_fill", "solid")),
    ("platform", ("平台", "平板", "地台", "地板", "platform")),
    ("tower", ("塔", "tower")),
    ("pillar_row", ("柱阵", "柱列", "柱子", "根柱", "柱", "pillar")),
    ("wall", ("墙", "wall")),
]

_FULLWIDTH = str.maketrans("０１２３４５６７８９（），：；＝ｘＸ－", "0123456789(),:;=xX-")


def _prep(text: str) -> str:
    return (text or "").translate(_FULLWIDTH).strip()


def _int_after(text: str, words: tuple[str, ...]) -> int | None:
    """匹配 `<词> [:=：为/用/是]? 数>` 形式（也支持词后直接跟数字）。"""
    alt = "|".join(re.escape(w) for w in words)
    m = re.search(rf"(?:{alt})\s*(?:[=:：]|为|用|是)?\s*(-?\d+)", text, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _count_before(text: str, units: tuple[str, ...]) -> int | None:
    """匹配中文量词前置：`N 级/根/个/层`。"""
    alt = "|".join(re.escape(u) for u in units)
    m = re.search(rf"(\d+)\s*(?:{alt})", text)
    return int(m.group(1)) if m else None


def _coords(text: str) -> list[int] | None:
    """坐标三元组：(x, y, z) / x=.. y=.. z=.."""
    m = re.search(r"\(?\s*(-?\d+)\s*[,，]\s*(-?\d+)\s*[,，]\s*(-?\d+)\s*\)?", text)
    if m:
        return [int(m.group(1)), int(m.group(2)), int(m.group(3))]
    m = re.search(r"x\s*=\s*(-?\d+)\s*[,，\s]*y\s*=\s*(-?\d+)\s*[,，\s]*z\s*=\s*(-?\d+)",
                  text, re.IGNORECASE)
    if m:
        return [int(m.group(1)), int(m.group(2)), int(m.group(3))]
    return None


def _triple(text: str) -> list[int] | None:
    m = re.search(r"(\d+)\s*[x×*]\s*(\d+)\s*[x×*]\s*(\d+)", text)
    return [int(m.group(1)), int(m.group(2)), int(m.group(3))] if m else None


def _pair(text: str) -> list[int] | None:
    m = re.search(r"(\d+)\s*[x×*]\s*(\d+)", text)
    return [int(m.group(1)), int(m.group(2))] if m else None


def _axis(text: str) -> str | None:
    m = re.search(r"沿\s*([xz])\s*轴", text, re.IGNORECASE) or \
        re.search(r"([xz])\s*方向", text, re.IGNORECASE) or \
        re.search(r"axis\s*[=:：]?\s*([xz])", text, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if "东西" in text or "东西向" in text:
        return "x"
    if "南北" in text or "南北向" in text:
        return "z"
    return None


def _blockid(text: str) -> int | None:
    v = _int_after(text, ("方块id", "blockid", "方块", "材料", "block"))
    if v is not None:
        return v
    m = re.search(r"(\d+)\s*号?\s*方块", text)
    return int(m.group(1)) if m else None


def _detect_type(text: str) -> str | None:
    low = text.lower()
    for ttype, kws in _TYPE_KEYWORDS:
        if any(k.lower() in low for k in kws):
            return ttype
    return None


def _extract(ttype: str, text: str) -> dict[str, Any]:
    """按类型抽取文本中的参数；抽不到的返回缺失（由调用方报错，绝不编默认值）。"""
    p: dict[str, Any] = {}
    o = _coords(text)
    if o is not None:
        p["origin"] = o
    bid = _blockid(text)
    if bid is not None:
        p["blockid"] = bid

    if ttype == "wall":
        ax = _axis(text)
        if ax:
            p["axis"] = ax
        for key, words in (("length", ("长度", "长", "length")),
                           ("height", ("高度", "高", "height")),
                           ("thickness", ("厚度", "厚", "thickness"))):
            v = _int_after(text, words)
            if v is not None:
                p[key] = v
    elif ttype == "platform":
        tri = _triple(text)
        if tri:  # 3x1x3 这类完整 dims
            p["dx"], p["dz"] = tri[0], tri[2]
        else:
            pair = _pair(text)
            if pair:
                p["dx"], p["dz"] = pair
        for key, words in (("dx", ("dx", "宽")), ("dz", ("dz", "深"))):
            v = _int_after(text, words)
            if v is not None:
                p[key] = v
    elif ttype in ("shell_box", "box_fill", "cleanup_region"):
        tri = _triple(text)
        if tri:
            p["dx"], p["dy"], p["dz"] = tri
        for key in ("dx", "dy", "dz"):
            v = _int_after(text, (key,))
            if v is not None:
                p[key] = v
        if ttype == "shell_box":
            for key, words in (("dx", ("宽",)), ("dy", ("高",)), ("dz", ("深", "长"))):
                v = _int_after(text, words)
                if v is not None and key not in p:
                    p[key] = v
    elif ttype == "tower":
        v = _int_after(text, ("高度", "高", "height"))
        if v is not None:
            p["height"] = v
    elif ttype == "pillar_row":
        c = _count_before(text, ("根柱", "根", "个柱", "个"))
        if c is None:
            c = _int_after(text, ("count", "根数", "柱数"))
        if c is not None:
            p["count"] = c
        for key, words in (("gap", ("间隔", "间距", "步长", "spacing", "gap")),
                           ("height", ("高度", "高", "height"))):
            v = _int_after(text, words)
            if v is not None:
                p[key] = v
    elif ttype == "stair_row":
        c = _count_before(text, ("级", "阶", "层"))
        if c is None:
            c = _int_after(text, ("count", "级数"))
        if c is not None:
            p["count"] = c
        v = _int_after(text, ("间隔", "间距", "步长", "spacing", "gap"))
        if v is not None:
            p["gap"] = v
    return p


def _normalize_param_keys(params: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (params or {}).items():
        kk = _KEY_ALIASES.get(str(k), str(k))
        if isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
            v = int(v.strip())
        out[kk] = v
    return out


def parse_request(text: str = "", params: dict[str, Any] | None = None,
                  task_type: str = "") -> dict[str, Any]:
    """自然语言/口语参数 → 封闭词表任务描述符（校验后返回）。失败 loudly ValueError。"""
    from . import plan_student  # 延迟导入，避免模块级环

    t = _prep(text)
    p = _normalize_param_keys(dict(params or {}))
    tt = (task_type or "").strip() or p.pop("task", None) or _detect_type(t)
    if not tt:
        raise ValueError(f"无法从文本识别任务类型（封闭词表 8 类：{sorted(plan_student._TASK_PARAM_KEYS)}）；"
                         f"请显式传 task_type 或在句子里写明类型关键词（墙/平台/盒子/柱/阶梯/清理/塔/实心）")
    tt = str(tt)
    extracted = _extract(tt, t)
    # 显式 params 覆盖文本抽取（用户明确给的优先）
    merged = {**extracted, **p}
    task = {"task": tt, "params": merged}
    plan_student._validate_task(task)  # 未知键/缺必填 loudly（消息带别名提示与合法键）
    return task
