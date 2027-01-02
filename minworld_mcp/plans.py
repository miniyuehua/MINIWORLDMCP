"""Plan IR + 执行引擎（P2/D0 合并步）：声明式操作计划 → 干跑优化 → 后端调度执行。

架构定位（llama.cpp 模式映射，用户拍板 2027-01-02）：
- 云端大模型 = 编译前端（唯一语义来源），产出结构化 Plan IR（MCP 内零自然语言）；
- 本模块 = 推理引擎：封闭词表校验（validation layer）、批量合并（吃掉 334× 往返税）、
  成本干跑（图优化 pass）、后端调度（Vulkan 算子层类比）、幂等重放（kv-cache 类比）；
- route_learner = 后端调度策略的学习组件（经验账本反哺 cost model）。

三条设计铁律（对"强化特定域训练"的修正，2027-01-02 用户讨论定案）：
1. API 事实不进神经网络权重，进 OP_SPECS 注册表（确定性代码）——版本更新时
   注册表跟着 version_rebase 走，组合知识存活；权重记住参数表会在版本更新后
   静默腐烂，与抗版本更新体系冲突。学生网络只学**组合**（哪些 op、什么顺序、什么模板）。
2. 数值不由网络逐 token 生成（网络算术不可靠）——网络产 op 骨架 + 参数槽位，
   坐标序列等数值由确定性代码从任务描述符计算填入（模板填充混合架构）。
3. "运行环境特异性"靠封闭词表 + 注册表校验强制（未知 op loudly 拒绝），
   不靠网络权重——环境漂移时失败是显性的，不是静默的。

递归：plan → subplan → op 两级展开为 D2 范围（本模块预留 subplan 校验入口，
深度受预算门控，防无限展开）。
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 成本常量
# 来源：EV-ROUTING-BENCH 真机基准（2027-01-01）
RTT_MS = 11.2                 # 单次 HTTP 往返（路由税）
NATIVE_US_PER_BLOCK = 21.6    # C++ 槽85 桥内执行：1000 块 21.6ms
LUA_US_PER_BLOCK_EST = 50.0   # Lua 写块估算（RU-LUA-SETBLOCK-EX 未证实前仅为占位估算）
MAX_ITEMS_PER_BATCH = 20000   # 单次写块上限（与 quick_ops 一致）

_WRITE_OPS = {"block_write", "block_fill", "scene_commit", "model_import"}

# ---------------------------------------------------------------- 算子注册表
# backends: [(backend_id, 对应 route_learner 路由名, cost 描述, available)]
# available=False 的后端如实登记不可用原因（证据纪律），调度器绝不选中。
OP_SPECS: dict[str, dict[str, Any]] = {
    "block_write": {
        "params": {"items": (list, True)},
        "intent": "block_write",
        "backends": [
            ("native_cpp_slot85", "mw_native_block_write", "31µs/格批量；往返税一次", True),
            ("lua_jit", "mw_lua_exec", "探索/原型用；setBlockEx 语义未证实(RU-LUA-SETBLOCK-EX)", False),
        ],
        "default_backend": "native_cpp_slot85",
    },
    "block_fill": {
        "params": {"origin": (list, True), "dims": (list, True), "blockid": (int, True), "state": (int, False)},
        "intent": "block_write",
        "expands_to": "block_write",
        "backends": [("native_cpp_slot85", "mw_native_block_write", "展开后批量写", True)],
        "default_backend": "native_cpp_slot85",
    },
    "verify_blocks": {
        "params": {"origin": (list, True), "dims": (list, True), "expect_blockid": (int, True),
                   "sample_rate": (float, False), "allow_empty": (bool, False),
                   "expect_count": (int, False)},
        "intent": "verify_blocks",
        "backends": [("cpp_read", "mw_block_get", "抽样回读权威验证", True)],
        "default_backend": "cpp_read",
    },
    "model_import": {
        "params": {"input_path": (str, False), "asset_id": (str, False), "target": (str, False)},
        "intent": "model_import",
        "backends": [
            ("route_c_api", "mw_model_import", "路线C 纯 API+缓存", True),
            ("ui_fallback", "mw_ui_fallback", "T2 应急；confirm+reason 门控", True),
        ],
        "default_backend": "route_c_api",
    },
    "lua": {
        "params": {"code": (str, True), "timeout_ms": (int, False)},
        "intent": "lua_glue",
        "backends": [("native_bridge", "mw_lua_exec", "胶水/探索", True)],
        "default_backend": "native_bridge",
    },
    "scene_commit": {
        "params": {"name": (str, False)},
        "intent": "scene_commit",
        "backends": [("quick_ops", "mw_scene_commit", "场景提交封装", True)],
        "default_backend": "quick_ops",
    },
}

VOCAB = sorted(OP_SPECS)  # 封闭词表：学生网络只能产这些 token


class PlanError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 校验（封闭词表）

def validate_ops(ops: Any) -> list[dict[str, Any]]:
    """Structural validation against the closed registry. Unknown ops are loudly rejected."""
    if not isinstance(ops, list) or not ops:
        raise PlanError("OPS_EMPTY", "ops 必须为非空列表")
    out = []
    for i, op in enumerate(ops):
        if not isinstance(op, dict) or "op" not in op:
            raise PlanError("OP_MALFORMED", f"ops[{i}] 缺少 'op' 字段")
        name = op["op"]
        spec = OP_SPECS.get(name)
        if spec is None:
            raise PlanError("UNKNOWN_OP",
                            f"ops[{i}] op='{name}' 不在封闭词表 {VOCAB} 中——环境特异性由注册表强制，"
                            f"新 op 需先登记 OP_SPECS 再使用")
        for pname, (ptype, required) in spec["params"].items():
            v = op.get(pname)
            if v is None:
                if required:
                    raise PlanError("PARAM_MISSING", f"ops[{i}] '{name}' 缺少必填参数 '{pname}'")
                continue
            if ptype is int and isinstance(v, bool):
                raise PlanError("PARAM_TYPE", f"ops[{i}] '{name}.{pname}' 需 int")
            if ptype is float and isinstance(v, int):
                v = float(v)
            if not isinstance(v, ptype):
                raise PlanError("PARAM_TYPE", f"ops[{i}] '{name}.{pname}' 需 {ptype.__name__}")
        if name == "block_fill":
            d = op["dims"]
            if len(d) != 3 or any((not isinstance(n, int)) or n <= 0 for n in d):
                raise PlanError("PARAM_VALUE", f"ops[{i}] dims 必须为 3 个正整数")
            if d[0] * d[1] * d[2] > MAX_ITEMS_PER_BATCH:
                raise PlanError("PARAM_VALUE",
                                f"ops[{i}] block_fill 体积 {d[0]*d[1]*d[2]} 超过单批上限 {MAX_ITEMS_PER_BATCH}，请拆分")
        if name == "block_write" and len(op["items"]) > MAX_ITEMS_PER_BATCH:
            raise PlanError("PARAM_VALUE", f"ops[{i}] items 超过单批上限 {MAX_ITEMS_PER_BATCH}")
        if name == "model_import" and not op.get("input_path") and not op.get("asset_id"):
            raise PlanError("PARAM_MISSING", f"ops[{i}] model_import 需 input_path 或 asset_id 之一")
        out.append(op)
    return out


def _fill_items(op: dict[str, Any]) -> list[list[int]]:
    x0, y0, z0 = op["origin"]
    dx, dy, dz = op["dims"]
    bid = op["blockid"]
    st = op.get("state", 0)
    return [[x0 + x, y0 + y, z0 + z, bid, st]
            for z in range(dz) for y in range(dy) for x in range(dx)]


def expand_and_merge(ops: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """图优化 pass：block_fill 展开 → 相邻写块 op 合并批量（≤20000/批）。

    返回 (执行序列, 优化报告)。只合并**相邻**写块（中间隔 lua/verify 则不合并，
    保持语义顺序）。"""
    expanded: list[dict[str, Any]] = []
    for op in ops:
        if op["op"] == "block_fill":
            expanded.append({"op": "block_write", "items": _fill_items(op),
                             "_src": op.get("id", "block_fill")})
        else:
            expanded.append(dict(op))
    merged: list[dict[str, Any]] = []
    stats = {"fills_expanded": sum(1 for o in ops if o["op"] == "block_fill"),
             "merges": 0, "batches": 0}
    buf: list[list[int]] = []
    def _flush():
        nonlocal buf
        for i in range(0, len(buf), MAX_ITEMS_PER_BATCH):
            merged.append({"op": "block_write", "items": buf[i:i + MAX_ITEMS_PER_BATCH]})
            stats["batches"] += 1
        buf = []
    for op in expanded:
        if op["op"] == "block_write":
            if merged and merged[-1]["op"] == "block_write" and buf:
                stats["merges"] += 1
            buf.extend(op["items"])
        else:
            _flush()
            merged.append(op)
    _flush()
    return merged, stats


# ---------------------------------------------------------------- 干跑（成本估算）

def _pick_backend(op_name: str) -> dict[str, Any]:
    spec = OP_SPECS[op_name]
    cands = [b for b in spec["backends"] if b[3]]
    sug = None
    try:
        from . import route_learner
        sug = route_learner.suggest(spec["intent"])
    except Exception:
        pass
    if sug and sug.get("method") not in ("cold_static",) and sug.get("routes"):
        route = sug["routes"][0]["route"]
        for bid, rname, cost, _av in cands:
            if rname == route:
                return {"backend": bid, "route": rname, "why": f"route_learner({sug['method']}, n={sug.get('samples')})",
                        "cost": cost}
    bid, rname, cost, _ = cands[0]
    return {"backend": bid, "route": rname, "why": f"静态默认（{cost}）", "cost": cost}


def dry_run(ops: list[dict[str, Any]]) -> dict[str, Any]:
    """图优化报告：合并结果、后端选择、往返数、预计耗时、门控需求。"""
    merged, mstats = expand_and_merge(ops)
    rtt = 0
    est_ms = 0.0
    gates: list[str] = []
    backends: list[dict[str, Any]] = []
    warnings: list[str] = []
    for op in merged:
        name = op["op"]
        sel = _pick_backend(name)
        backends.append({"op": name, **sel})
        if name == "verify_blocks":
            rate = float(op.get("sample_rate", 0.05))
            d = op["dims"]
            vol = d[0] * d[1] * d[2]
            samples = max(1, min(int(vol * rate), 64))
            rtt += samples  # verify 本身零额外往返，成本只在抽样读
            est_ms += RTT_MS * samples
            if samples >= 16:
                warnings.append(f"verify_blocks 抽样 {samples} 次 = {samples} 次往返（{RTT_MS*samples:.0f}ms）："
                                f"考虑降低 sample_rate 或合并区域")
        else:
            rtt += 1
            if name == "block_write":
                n = len(op["items"])
                est_ms += (NATIVE_US_PER_BLOCK * n / 1000.0) if sel["backend"] == "native_cpp_slot85" \
                    else (LUA_US_PER_BLOCK_EST * n / 1000.0)
            elif name == "lua":
                est_ms += 5.0  # 估算
        if name in _WRITE_OPS and name not in gates:
            gates.append(name)
    est_ms += RTT_MS * rtt
    return {
        "ok": True, "op_count_in": len(ops), "op_count_exec": len(merged),
        "optimization": mstats, "rtt_count": rtt, "est_ms": round(est_ms, 1),
        "gates_required": gates, "backends": backends, "warnings": warnings,
        "cost_model": {"rtt_ms": RTT_MS, "native_us_per_block": NATIVE_US_PER_BLOCK,
                       "source": "EV-ROUTING-BENCH"},
    }


def plan_id(ops: list[dict[str, Any]]) -> str:
    blob = json.dumps(ops, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


# ---------------------------------------------------------------- 执行

_DONE: dict[str, set[int]] = {}   # plan_id -> 已完成 op 序号（幂等重放）
_DONE_TS: dict[str, float] = {}   # plan_id -> 最近一次 execute 时间（TTL 裁剪用）
# EV-AUDIT-FIX: 幂等账本此前是纯内存 dict，进程重启即丢（跨重启"断点续跑"名不副实）、
# 永不清理无界增长。现在持久化到 runtime/plan_done.json，带 24h TTL 与容量上限。
_DONE_PATH = Path(__file__).resolve().parent.parent / "runtime" / "plan_done.json"
_DONE_TTL_S = 24 * 3600.0
_DONE_MAX_ENTRIES = 500


def _load_done() -> None:
    if _DONE_PATH.exists():
        try:
            raw = json.loads(_DONE_PATH.read_text(encoding="utf-8"))
            now = time.time()
            for pid, rec in (raw or {}).items():
                ts = float(rec.get("ts") or 0.0)
                if now - ts < _DONE_TTL_S:
                    _DONE[pid] = {int(i) for i in (rec.get("done") or [])}
                    _DONE_TS[pid] = ts
        except Exception:
            pass


def _save_done() -> None:
    try:
        now = time.time()
        # prune：过期 + 容量上限（最旧优先淘汰）
        stale = [p for p, ts in _DONE_TS.items() if now - ts >= _DONE_TTL_S]
        for p in stale:
            _DONE.pop(p, None)
            _DONE_TS.pop(p, None)
        while len(_DONE) > _DONE_MAX_ENTRIES:
            oldest = min(_DONE_TS, key=lambda p: _DONE_TS.get(p, 0.0))
            _DONE.pop(oldest, None)
            _DONE_TS.pop(oldest, None)
        _DONE_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {p: {"done": sorted(d), "ts": _DONE_TS.get(p, now)} for p, d in _DONE.items()}
        tmp = _DONE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_DONE_PATH)
    except Exception:
        pass  # 持久化失败绝不阻塞执行（内存态仍在，行为等同旧版）


_load_done()
_EXEC_HISTORY: list[dict[str, Any]] = []


def _resolve_obj() -> str:
    from . import session_cache
    w = session_cache.world_instance()
    return w.get("obj") or w.get("wid") or ""


def _exec_block_write(op: dict[str, Any], _sel: dict[str, Any]) -> dict[str, Any]:
    from . import native_bridge as nb
    res = nb.block_write(_resolve_obj(), "World", 85, op["items"], 3)
    done, failed = int(res.get("done", 0)), int(res.get("failed", 0))
    # ok 判定必须看 done/failed 计数，不能只看传输层 ok（真机教训 EV-PLAN-IR-D0：
    # failed=1 时传输层仍 ok=True——正是 verify_blocks 在真机抓出的问题）
    return {"ok": done > 0 and failed == 0, "written": done, "failed": failed,
            "raw": {"elapsed_us": res.get("elapsed_us"), "last_ret": res.get("last_ret")}}


def _exec_verify(op: dict[str, Any], _sel: dict[str, Any]) -> dict[str, Any]:
    """抽样回读验证。两种语义（EV-SEM-V2 修复：非实心形状不再把合法空格判为失配）：
    - 实心（默认/无 expect_count）：空格或异料都算 mismatch（原语义）。
    - 形状化（allow_empty=True + expect_count）：bbox 内空格合法，只查「占格异料」；
      全量覆盖（checked==vol）时额外精确校验 occupied == expect_count。
    """
    from . import native_ops
    x0, y0, z0 = op["origin"]
    dx, dy, dz = op["dims"]
    rate = float(op.get("sample_rate", 0.05))
    vol = dx * dy * dz
    allow_empty = bool(op.get("allow_empty"))
    expect_count = op.get("expect_count")
    samples = max(1, min(int(vol * rate), 64))
    step = max(1, vol // samples)
    mism = 0          # 占格异料（或实心语义下的空格）
    empty = 0
    checked = 0
    flat = 0
    for z in range(dz):
        for y in range(dy):
            for x in range(dx):
                if flat % step == 0 and checked < 64:
                    g = native_ops.block_get(x0 + x, y0 + y, z0 + z)
                    bid = g.get("blockid") or 0
                    if bid != op["expect_blockid"]:
                        if allow_empty and bid == 0:
                            empty += 1   # 形状化语义：合法空格
                        else:
                            mism += 1
                    checked += 1
                flat += 1
    occupied = checked - empty
    full_cover = checked == vol
    count_ok = True
    if allow_empty and expect_count is not None and full_cover:
        count_ok = occupied == int(expect_count)   # 全量覆盖 → 占格数精确校验
    ok = (mism == 0) and count_ok
    return {"ok": ok, "checked": checked, "mismatches": mism,
            "expect_blockid": op["expect_blockid"], "allow_empty": allow_empty,
            "occupied": occupied, "full_cover": full_cover,
            **({"expect_count": int(expect_count)} if expect_count is not None else {})}


def _exec_model_import(op: dict[str, Any], _sel: dict[str, Any]) -> dict[str, Any]:
    from . import quick_ops
    res = quick_ops.model_quick(input_path=op.get("input_path"), asset_id=op.get("asset_id"),
                                target=op.get("target"))
    return {"ok": bool(res.get("ok", res.get("success"))), "raw_keys": sorted(res)[:8]}


def _exec_lua(op: dict[str, Any], _sel: dict[str, Any]) -> dict[str, Any]:
    from . import native_bridge as nb
    res = nb.lua(op["code"], timeout_ms=int(op.get("timeout_ms", 5000)), detail="full")
    return {"ok": bool(res.get("ok")), "results": res.get("results")}


def _exec_scene_commit(op: dict[str, Any], _sel: dict[str, Any]) -> dict[str, Any]:
    from . import quick_ops
    res = quick_ops.scene_commit(name=op.get("name") or None, confirm=True)
    return {"ok": bool(res.get("ok", res.get("success")))}


_EXEC = {
    ("block_write", "native_cpp_slot85"): _exec_block_write,
    ("verify_blocks", "cpp_read"): _exec_verify,
    ("model_import", "route_c_api"): _exec_model_import,
    ("lua", "native_bridge"): _exec_lua,
    ("scene_commit", "quick_ops"): _exec_scene_commit,
}


def execute(ops: list[dict[str, Any]], confirm: bool = False) -> dict[str, Any]:
    """Execute a validated plan with backend dispatch, idempotent replay, experience recording."""
    ops = validate_ops(ops)
    if any(o["op"] in _WRITE_OPS for o in ops) and not confirm:
        raise PlanError("PLAN_CONFIRM_REQUIRED",
                        "计划包含写操作（" + "/".join(sorted({o['op'] for o in ops if o['op'] in _WRITE_OPS})) +
                        "），需 confirm=true")
    pid = plan_id(ops)
    merged, mstats = expand_and_merge(ops)
    done = _DONE.setdefault(pid, set())
    _DONE_TS[pid] = time.time()
    results: list[dict[str, Any]] = []
    t0 = time.monotonic()
    for idx, op in enumerate(merged):
        if idx in done:
            results.append({"idx": idx, "op": op["op"], "skipped": True,
                            "why": "幂等重放：先前已成功"})
            continue
        sel = _pick_backend(op["op"])
        fn = _EXEC.get((op["op"], sel["backend"]))
        op_t0 = time.monotonic()
        if fn is None:
            res = {"ok": False, "error": f"后端 {sel['backend']} 无执行体"}
        else:
            try:
                res = fn(op, sel)
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            from . import route_learner
            # EV-AUDIT-FIX: 每个 op 记录自身耗时（此前用计划起点 t0 的累计值，第 N 个 op
            # 背上前 N 个 op 的总耗时，成本模型持续学歪）。
            route_learner.record(OP_SPECS[op["op"]]["intent"], sel["route"], bool(res.get("ok")),
                                 (time.monotonic() - op_t0) * 1000.0,
                                 n_items=len(op.get("items", [])))
        except Exception:
            pass
        entry = {"idx": idx, "op": op["op"], "backend": sel["backend"],
                 "via": "plan_engine", **res}
        results.append(entry)
        if res.get("ok"):
            done.add(idx)
            _save_done()
        else:
            break  # 失败即停：重放时从断点续跑（幂等）
    elapsed = round((time.monotonic() - t0) * 1000.0, 1)
    all_ok = all(r.get("ok") for r in results)
    _EXEC_HISTORY.append({"ts": time.time(), "plan_id": pid, "ok": all_ok, "elapsed_ms": elapsed})
    return {"ok": all_ok, "plan_id": pid, "plan_replayable": True,
            "done_count": len(done), "op_count_exec": len(merged),
            "optimization": mstats, "elapsed_ms": elapsed, "results": results}
