"""T3 深层原生调试层：门控直调虚表槽 / callv / 内存探测的终极逃生舱。

分层模型见 docs/skills/README.md：
  T0 观测        mw_ping / mw_brief / mw_game_status / mw_native_status ...
  T1 主链 API    业务工具（方块 / 模型 / 会话 / 地图）
  T2 应急 UI     mw_ui_fallback（confirm + reason，桥 API 失效/超时后）
  T3 深层原生    mw_native_callv / mw_native_probe（confirm + reason，本模块）

【证据先行纪律】调用 T3 前必须持有实际证据（mw_brief / 状态工具的真实返回值），
证明 T1/T2 无法达成、或需要尚未封装的原生能力；reason 字段必须引用该证据。
T3 的价值在于"让 AI 知道它存在但不轻易使用"：绝不做 T1 的替代品。

安全护栏（继承项目红线）：
  - callv 走桥 v2.7.1+ 端点：func 必须落在游戏模块镜像内、obj 经 RPM 可读校验；
  - 槽位形式（callv_slot）由活虚表 + RTTI instance-of 解析函数地址，不手搓地址；
  - 未经 tools/vtable_disasm.py 离线审定语义的槽位严禁盲调（历史崩溃教训）。
"""
from __future__ import annotations

import os
from typing import Any

from . import native_bridge

GATE_ERROR_CODES = ("DEEP_NATIVE_DISABLED", "DEEP_NATIVE_NOT_CONFIRMED", "REASON_REQUIRED")


def deep_enabled() -> bool:
    """Global kill switch: MW_DEEP_NATIVE=0 disables the whole T3 layer."""
    return os.environ.get("MW_DEEP_NATIVE", "1") != "0"


def check_deep_gate(confirm: bool, reason: str) -> dict[str, Any] | None:
    """Return a structured refusal when gating fails, else None (allowed)."""
    if not deep_enabled():
        return {
            "ok": False, "tier": "T3", "error_code": "DEEP_NATIVE_DISABLED",
            "error": "深层原生层已被环境变量 MW_DEEP_NATIVE=0 停用；请回到 T1 纯 API 或 T2 应急 UI 通道",
        }
    if not confirm:
        return {
            "ok": False, "tier": "T3", "error_code": "DEEP_NATIVE_NOT_CONFIRMED",
            "error": "T3 深层原生是终极逃生舱：必须显式传 confirm=True 才会执行（写操作语义）",
        }
    if not (reason or "").strip():
        return {
            "ok": False, "tier": "T3", "error_code": "REASON_REQUIRED",
            "error": "必须提供非空 reason，引用实际证据（mw_brief / 状态工具返回值）说明 T1/T2 为何无法达成",
        }
    return None


def deep_callv(obj: str, name: str = "", func: str = "", slot: int | None = None,
               arg1: int = 0, arg2: int = 0, arg3: int = 0, arg4: int = 0, arg5: int = 0,
               coord: Any = "", timeout: float = 10.0) -> dict[str, Any]:
    """Gated direct native call. Slot form (RTTI-vetted) is preferred over raw func address."""
    if slot is not None:
        res = native_bridge.callv_slot(obj, name, int(slot), arg1=arg1, arg2=arg2, arg3=arg3,
                                       arg4=arg4, arg5=arg5, coord=coord, timeout=timeout)
    else:
        if not func:
            return {"ok": False, "tier": "T3", "error_code": "FUNC_OR_SLOT_REQUIRED",
                    "error": "必须提供 slot（优先，需离线审定）或 func（游戏模块内 RVA/VA hex）之一"}
        res = native_bridge.callv(obj, func, arg1=arg1, arg2=arg2, arg3=arg3,
                                  arg4=arg4, arg5=arg5, coord=coord, timeout=timeout)
    res["tier"] = "T3"
    res["form"] = "slot" if slot is not None else "func"
    return res


def deep_probe(kind: str = "probe", addr: str = "", read: int = 64, rtti_name: str = "",
               read_bytes: int = 64, max_results: int = 20, since: int = 0, limit: int = 100,
               level: str = "", event: str = "", timeout: float = 30.0) -> dict[str, Any]:
    """Gated deep read-only diagnostics: memory probe / RTTI heap scan / bridge op logs."""
    kind = (kind or "probe").strip().lower()
    if kind == "probe":
        if not addr:
            return {"ok": False, "tier": "T3", "error_code": "ADDR_REQUIRED",
                    "error": "kind=probe 需要提供 addr（hex 地址）"}
        res = native_bridge.probe(addr, read=read, timeout=timeout)
    elif kind == "objects":
        if not rtti_name:
            return {"ok": False, "tier": "T3", "error_code": "RTTI_NAME_REQUIRED",
                    "error": "kind=objects 需要提供 rtti_name（RTTI 已知类名，如 World）"}
        res = native_bridge.objects(rtti_name, read_bytes=read_bytes,
                                    max_results=max_results, timeout=timeout)
    elif kind == "logs":
        res = native_bridge.logs(since=since, limit=limit, level=level, event=event)
    else:
        return {"ok": False, "tier": "T3", "error_code": "KIND_UNSUPPORTED",
                "error": "kind 仅支持 probe / objects / logs"}
    res["tier"] = "T3"
    res["kind"] = kind
    return res
