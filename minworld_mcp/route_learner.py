"""学习型路由核心（v0）：贝叶斯频带臂冷启动 → 线性上下文模型升级。

MoE 对应物：router 权重不再写死，执行结果反哺路由决策。

三段学习阶梯（诚实版）：
1. 冷启动（intent 样本 < N_COLD）：不给建议，回落静态路由表（docs/skills/README.md #路由表）。
2. 频带臂（N_COLD <= 样本 < N_WARM）：每条 (intent, route) 臂维护 Beta(1,1) 后验，
   得分 = 后验均值 + 探索红利 0.1/sqrt(n)（UCB1 风格，确定性、可测试）。
3. 上下文线性模型（intent 样本 >= N_WARM 且特征充分）：在线 logistic 回归（纯 python
   SGD，L2 正则），特征 [1, log1p(n_items), bridge_online]，按 (intent, route) 分别拟合
   成功概率；无 numpy/torch/GPU 依赖——路由推理是微秒级任务，Vulkan/网络推理纯属浪费
   （详见 docs/skills/README.md 学习回路节）。

真正的子神经网络升级（numpy 2 层 MLP）留待账本数千样本后开启；冷启动就上神经网络
是过拟合制造机——这是"证据先行"纪律在建模上的直接体现。

递归思想：intent 支持层级路径（如 ``block_write.bulk``）。建议时子 intent 样本不足
自动上卷父 intent（递归上卷）；plan IR（P2）落地后路由递归发生在 plan→op 两级，
递归深度受预算门控，防无限递归。
"""

from __future__ import annotations

import json
import math
import random
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR

LEDGER_PATH = RUNTIME_DIR / "routing_experience.jsonl"
_LEDGER_MAX_BYTES = 4 * 1024 * 1024

N_COLD = 3       # 少于此样本数：不给学习建议，回落静态表
N_WARM = 50      # 达到此样本数：启用线性上下文模型
_EXPLORATION = 0.10

# intent 归组：同一意图下的可选路线（arms）才是路由学习对象
INTENT_OF: dict[str, str] = {
    "mw_native_block_write": "block_write", "mw_block_place_blocks": "block_write",
    "mw_block_remove_blocks": "block_write", "mw_native_batch": "block_write",
    "mw_lua_exec": "lua_glue", "mw_native_session": "lua_glue",
    "mw_scene_commit": "scene_commit",
    "mw_model_import": "model_import", "mw_model_set": "model_import",
    "mw_model_recover": "model_import", "mw_model_local_remove": "model_import",
    "mw_ui_fallback": "ui_fallback", "mw_ui_tree_probe": "ui_fallback",
    "mw_native_callv": "deep_native", "mw_native_probe": "deep_native",
}
# intent -> 特征键（record 时从 data 提取，缺省 0）
_N_ITEMS_KEYS = ("n_items", "written", "blocks", "count")

STATIC_TABLE: dict[str, dict[str, str]] = {
    # 来自真机基准（EV-ROUTING-BENCH）：往返 11.2ms；C++ 批量 31µs/格 vs 单发 10.4ms/块
    "block_write": {"route": "mw_native_block_write", "why": "批量写 31µs/格；单发 334×差距全在往返；n_items>=200 必须走批量"},
    "lua_glue": {"route": "mw_native_session", "why": "多步 Lua 合并进持久会话摊薄 11.2ms/次往返；探索期可 mw_lua_exec 但勿连续 >10"},
    "model_import": {"route": "mw_model_import", "why": "路线 C 纯 API+缓存；失败先 mw_ui_tree_probe 诊断再考虑 T2"},
    "scene_commit": {"route": "mw_scene_commit", "why": "唯一封装入口；失败按 next hints 回溯方块来源"},
    "ui_fallback": {"route": "mw_ui_tree_probe", "why": "先只读诊断控件可达性，再 mw_ui_fallback(confirm+reason)"},
    "deep_native": {"route": "mw_native_probe", "why": "先只读 probe 拿证据（含 module_rva），再决定是否 callv"},
}


def intent_of(tool: str) -> str:
    """Map a tool name to its routing intent group (unknown tools: name itself)."""
    return INTENT_OF.get(tool, tool)


def _extract_n(data: dict[str, Any] | None) -> int:
    if not isinstance(data, dict):
        return 0
    for k in _N_ITEMS_KEYS:
        v = data.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
        if isinstance(v, (list, tuple)):
            return len(v)
    return 0


def record(intent: str, route: str, ok: bool, latency_ms: float,
           n_items: int = 0, bridge_online: bool | None = None) -> None:
    """Append one routing experience. Failures must never block business."""
    try:
        LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": round(time.time(), 3), "intent": intent, "route": route,
               "ok": bool(ok), "latency_ms": round(latency_ms, 1), "n_items": int(n_items)}
        if bridge_online is not None:
            rec["bridge_online"] = bool(bridge_online)
        if LEDGER_PATH.exists() and LEDGER_PATH.stat().st_size > _LEDGER_MAX_BYTES:
            _trim(LEDGER_PATH)
        with LEDGER_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _trim(p: Path, keep: int = 4000) -> None:
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-keep:]
        tmp = p.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _load(intent: str) -> list[dict[str, Any]]:
    """Records whose intent matches exactly or is a child (hierarchical roll-up)."""
    if not LEDGER_PATH.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        data = LEDGER_PATH.read_text(encoding="utf-8")[-512 * 1024:]
        for line in data.splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            ri = rec.get("intent", "")
            if ri == intent or ri.startswith(intent + "."):
                out.append(rec)
    except Exception:
        return []
    return out


# ---------------------------------------------------------------- bandit (warm)

def _bandit_rank(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    per: dict[str, dict[str, float]] = defaultdict(lambda: {"n": 0, "s": 0.0, "lat": []})
    for r in recs:
        d = per[r.get("route", "?")]
        d["n"] += 1
        d["s"] += 1.0 if r.get("ok") else 0.0
        if r.get("ok") and isinstance(r.get("latency_ms"), (int, float)):
            d["lat"].append(r["latency_ms"])
    out = []
    for route, d in per.items():
        n = int(d["n"])
        beta = (d["s"] + 1.0) / (n + 2.0)  # Beta(1,1) posterior mean
        lats = sorted(d["lat"])
        mean_lat = sum(lats) / len(lats) if lats else -1.0
        score = beta + _EXPLORATION / math.sqrt(max(n, 1))
        out.append({"route": route, "n": n, "success_rate": round(beta, 3),
                    "mean_latency_ms": round(mean_lat, 1) if mean_lat >= 0 else None,
                    "score": round(score, 4)})
    out.sort(key=lambda x: (-x["score"], x["mean_latency_ms"] if x["mean_latency_ms"] is not None else 1e9))
    return out


# ------------------------------------------------- linear context model (warm+)

def _features(rec: dict[str, Any]) -> list[float]:
    return [1.0, math.log1p(max(rec.get("n_items", 0), 0)),
            1.0 if rec.get("bridge_online") else 0.0]


def _fit_logistic(X: list[list[float]], y: list[float], epochs: int = 120,
                  lr: float = 0.35, l2: float = 1e-3) -> list[float]:
    """Pure-python logistic regression via mini SGD. Tiny data, tiny cost."""
    if not X:
        return []
    dim = len(X[0])
    w = [0.0] * dim
    rng = random.Random(7)
    idx = list(range(len(X)))
    n = max(len(X), 1)
    for _ in range(epochs):
        rng.shuffle(idx)
        for i in idx:
            z = sum(wj * xj for wj, xj in zip(w, X[i]))
            p = 1.0 / (1.0 + math.exp(-max(min(z, 30.0), -30.0)))
            g = (p - y[i])
            for j in range(dim):
                w[j] -= lr * (g * X[i][j] + l2 * w[j]) / math.sqrt(n)
    return w


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(min(z, 30.0), -30.0)))


def _linear_rank(intent: str, recs: list[dict[str, Any]],
                 n_items: int, bridge_online: bool | None) -> dict[str, Any] | None:
    """Per-route logistic P(success | features). Returns None if data degenerate."""
    xq = [1.0, math.log1p(max(n_items, 0)), 1.0 if bridge_online else 0.0]
    routes = sorted({r.get("route", "?") for r in recs})
    ranked: list[dict[str, Any]] = []
    for route in routes:
        rr = [r for r in recs if r.get("route") == route]
        X = [_features(r) for r in rr]
        y = [1.0 if r.get("ok") else 0.0 for r in rr]
        if len(set(y)) < 2:  # 全成功/全失败：Beta 后验均值外推（不确定性大，明确打标）
            s_cnt = sum(y)
            p_ext = (s_cnt + 1.0) / (len(y) + 2.0)
            ranked.append({"route": route, "n": len(rr),
                           "success_rate": round(p_ext, 3), "score": round(p_ext, 4),
                           "extrapolated": True})
            continue
        w = _fit_logistic(X, y)
        p = _sigmoid(sum(wj * xj for wj, xj in zip(w, xq)))
        lats = [r["latency_ms"] for r in rr if r.get("ok") and isinstance(r.get("latency_ms"), (int, float))]
        ranked.append({"route": route, "n": len(rr), "p_success": round(p, 3),
                       "mean_latency_ms": round(sum(lats) / len(lats), 1) if lats else None,
                       "score": round(p, 4)})
    scored = [r for r in ranked if "score" in r]
    if not scored:
        return None
    scored.sort(key=lambda x: (-x["score"], x["mean_latency_ms"] if x.get("mean_latency_ms") is not None else 1e9))
    return {"method": "linear_context", "routes": ranked}


# ------------------------------------------------------------------ suggest API

def suggest(intent: str, n_items: int = 0, bridge_online: bool | None = None) -> dict[str, Any]:
    """Ranked route suggestions for an intent; hierarchical roll-up when cold."""
    recs = _load(intent)
    method, note = "cold_static", None
    if len(recs) < N_COLD and "." in intent:  # 递归上卷父 intent
        parent = intent.rsplit(".", 1)[0]
        prec = _load(parent)
        if len(prec) >= N_COLD:
            recs, method = prec, f"cold_rollup:{parent}"
    if len(recs) < N_COLD:
        st = STATIC_TABLE.get(intent)
        return {"intent": intent, "method": "cold_static", "samples": len(recs),
                "routes": [{"route": st["route"], "why": st["why"]} for st in ([st] if st else [])],
                "note": "样本不足，回落静态路由表"}
    if len(recs) >= N_WARM:
        lr = _linear_rank(intent, recs, n_items, bridge_online)
        if lr:
            lr["intent"], lr["samples"] = intent, len(recs)
            return lr
        note = "上下文模型退化，回落频带臂"
    return {"intent": intent, "method": method if method != "cold_static" else "beta_bandit",
            "samples": len(recs), "routes": _bandit_rank(recs), "note": note}


def record_call(tool: str, ok: bool, elapsed_ms: float, data: dict[str, Any] | None = None) -> None:
    """Auto-record from server._respond: tool -> intent, route = tool itself."""
    record(intent_of(tool), tool, ok, elapsed_ms, n_items=_extract_n(data))


def suggest_for_recent(top_k: int = 3) -> list[dict[str, Any]]:
    """Suggestions for the most frequent intents in recent experience."""
    counts: dict[str, int] = defaultdict(int)
    try:
        if LEDGER_PATH.exists():
            for line in LEDGER_PATH.read_text(encoding="utf-8")[-256 * 1024:].splitlines()[-500:]:
                try:
                    counts[json.loads(line).get("intent", "")] += 1
                except Exception:
                    continue
    except Exception:
        return []
    out = []
    for it, _n in sorted(counts.items(), key=lambda kv: -kv[1])[:top_k * 3]:
        s = suggest(it)
        if s["method"] == "cold_static" or not s.get("routes"):
            continue
        # 只有存在真实分叉（≥2 条臂）的 intent 才有学习价值（注意力预算有限）
        if len({r["route"] for r in s["routes"]}) < 2:
            continue
        out.append(s)
        if len(out) >= top_k:
            break
    return out


def stats() -> dict[str, Any]:
    """Ledger overview for brief.routing: intents, samples, routes per intent."""
    total = 0
    per: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    try:
        if LEDGER_PATH.exists():
            for line in LEDGER_PATH.read_text(encoding="utf-8")[-512 * 1024:].splitlines()[-3000:]:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                it = r.get("intent", "?")
                per[it][r.get("route", "?")] += 1
                total += 1
    except Exception:
        pass
    return {"total_samples": total, "intents": {k: dict(v) for k, v in per.items()},
            "n_cold": N_COLD, "n_warm": N_WARM,
            "ledger": str(LEDGER_PATH)}
