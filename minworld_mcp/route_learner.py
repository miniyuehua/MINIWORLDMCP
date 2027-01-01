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


# 拟合权重缓存（剖析发现：dry_run→suggest 热路径每次 propose 重跑 120 轮 SGD ~43ms，
# 学生前向反而只有 ~25ms——缓存跳了前向却省不了墙钟。账本指纹（mtime_ns, size）
# 为失效键：账本未变直接复用权重，变化即重拟合。键数有限（route×指纹），超限清空。）
_FIT_WEIGHTS: dict[tuple, list[float]] = {}
_FIT_WEIGHTS_MAX = 64


def _ledger_fp() -> tuple | None:
    try:
        if LEDGER_PATH.exists():
            st = LEDGER_PATH.stat()
            return (st.st_mtime_ns, st.st_size)
    except Exception:
        pass
    return None


def _fit_logistic_cached(route: str, X: list[list[float]], y: list[float]) -> list[float]:
    ck = (route, _ledger_fp())
    w = _FIT_WEIGHTS.get(ck)
    if w is None:
        w = _fit_logistic(X, y)
        if len(_FIT_WEIGHTS) >= _FIT_WEIGHTS_MAX:
            _FIT_WEIGHTS.clear()
        _FIT_WEIGHTS[ck] = w
    return w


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
        w = _fit_logistic_cached(route, X, y)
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


# ============================================================================
# cascade router（D2 修订版）：student_first vs teacher_direct 的 LinUCB 决策臂
#
# 方法论来源：Hua & Artzi, "Trading Off Autonomy and Learning with Adaptive
# LLM Cascades"（Cornell, arXiv:2612.45373）。关键移植点：
# 1. LinUCB + 单一 τ 旋钮：τ 语义 =「跳过教师时出错概率的上界」。
# 2. 探索加权修正（论文消融最值钱的发现）：探索红利只给可观察奖励的臂
#    （teacher_direct——教师被调用即产出 plan，Agr 可精确计算）；
#    student_first 的红利恒为 0。注意：本项目的增强是 student_first 在
#    verify_blocks 回读后奖励变为可观察（论文没有环境真值），其不确定性
#    由奖励历史直接处理，不需要 optimism。
# 3. 特征只取任务描述符（决策时与回流时同构，无外部状态）：7 维。
# 与通用 bandit/logistic 分开实现：臂的可观察性不对称，通用代码不支持。
# 失败绝不阻塞业务（与 record() 同纪律）。
# ============================================================================

CASCADE_ARMS = ("student_first", "teacher_direct")
# ledger-only 臂：cache_hit（EV-CACHE-1 形状键缓存命中的独立记账）。可回流奖励
# 供账本观测，但 select 永不推荐（缓存是学生路径的透明优化，不是路由分叉）。
CASCADE_LEDGER_ARMS = CASCADE_ARMS + ("cache_hit",)
CASCADE_STATE_PATH = RUNTIME_DIR / "cascade_router.json"
CASCADE_TAU_DEFAULT = 0.5   # reward: 有用教师调用 = (1-tau)/tau；tau 越大越少调教师
CASCADE_ALPHA_DEFAULT = 0.10


def cascade_features(task: dict) -> list[float]:
    """Context vector，7 维：[1, task_type one-hot(5), log1p(规模)]。

    select（决策时）与 update（回流时）用同一函数，保证特征同构。
    未知任务类型 one-hot 全零（封闭词表外 → 靠 student 的 loudly 拒绝兜底）。
    """
    from .plan_student import TASK_TYPES  # 延迟导入避免环
    ttype = task.get("task", "")
    x = [1.0] + [1.0 if ttype == t else 0.0 for t in TASK_TYPES]
    p = task.get("params", {}) or {}
    dims = p.get("dims") or [p.get("dx", p.get("length", 1)), p.get("dy", p.get("height", 1)),
                             p.get("dz", p.get("thickness", 1))]
    try:
        scale = 1.0
        for d in dims[:3]:
            scale *= max(float(d), 1.0)
        if p.get("count"):
            scale *= float(p["count"])
    except (TypeError, ValueError):
        scale = 1.0
    x.append(math.log1p(max(scale - 1.0, 0.0)))
    return x


def _mat_inv(m: list[list[float]]) -> list[list[float]]:
    """Gauss-Jordan 求逆（带部分主元），纯 python，d=7 足够快。"""
    n = len(m)
    a = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(m)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            raise ValueError("singular matrix")
        a[col], a[piv] = a[piv], a[col]
        d = a[col][col]
        a[col] = [v / d for v in a[col]]
        for r in range(n):
            if r != col and a[r][col]:
                f = a[r][col]
                a[r] = [v - f * w for v, w in zip(a[r], a[col])]
    return [row[n:] for row in a]


class _CascadeLinUCB:
    """两臂 LinUCB；状态持久化 runtime/cascade_router.json（A/b/计数/tau/alpha）。"""

    def __init__(self) -> None:
        self.A: dict[str, list[list[float]]] = {}
        self.b: dict[str, list[float]] = {}
        self.n: dict[str, int] = {a: 0 for a in CASCADE_ARMS}
        self.tau = CASCADE_TAU_DEFAULT
        self.alpha = CASCADE_ALPHA_DEFAULT
        self.last_rebase: dict[str, Any] | None = None
        self.vocab_drift: dict[str, Any] | None = None
        self._load()

    def _load(self) -> None:
        try:
            if CASCADE_STATE_PATH.exists():
                d = json.loads(CASCADE_STATE_PATH.read_text(encoding="utf-8"))
                self.A = d.get("A", {})
                self.b = d.get("b", {})
                n_in = d.get("n", {}) if isinstance(d.get("n"), dict) else {}
                self.n = {a: int(n_in.get(a, 0)) for a in CASCADE_ARMS}
                for a, v in n_in.items():   # ledger-only 臂（cache_hit）计数也保留
                    if a not in self.n:
                        self.n[a] = int(v)
                self.tau = float(d.get("tau", CASCADE_TAU_DEFAULT))
                self.alpha = float(d.get("alpha", CASCADE_ALPHA_DEFAULT))
                lr = d.get("last_rebase")
                if isinstance(lr, dict):
                    self.last_rebase = lr
                vd = d.get("vocab_drift")
                if isinstance(vd, dict):
                    self.vocab_drift = vd
        except Exception:
            pass  # 状态损坏 → 冷启动重算，绝不阻塞

    def _save(self) -> None:
        try:
            CASCADE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = CASCADE_STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"A": self.A, "b": self.b, "n": self.n,
                                       "tau": self.tau, "alpha": self.alpha,
                                       "last_rebase": self.last_rebase,
                                       "vocab_drift": self.vocab_drift},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(CASCADE_STATE_PATH)
        except Exception:
            pass

    def _dims_ok(self, arm: str, d: int) -> bool:
        m = self.A.get(arm)
        return isinstance(m, list) and len(m) == d and all(len(r) == d for r in m)

    def select(self, x: list[float], alpha: float | None = None) -> dict[str, Any]:
        """LinUCB 决策。student_first 红利恒 0（探索加权修正）。

        特征维度变化（任务词表扩展/收缩）= 语义漂移：陈旧维度的臂状态自动遗忘
        （A/b 丢弃、n 清零），教师臂回到冷启动探索——与 cascade_decay 同一哲学。
        """
        d = len(x)
        stale = [arm for arm in CASCADE_LEDGER_ARMS
                 if (arm in self.A or self.n.get(arm, 0)) and not self._dims_ok(arm, d)]
        if stale:
            for arm in stale:
                self.A.pop(arm, None)
                self.b.pop(arm, None)
                self.n[arm] = 0
            self.vocab_drift = {"ts": round(time.time(), 3), "forgotten": stale,
                                "feature_dim": d}
            self._save()
        alpha = self.alpha if alpha is None else float(alpha)
        out: dict[str, Any] = {"scores": {}, "bonus": {}, "p_mean": {}, "samples": dict(self.n)}
        best, best_arm = -1e18, CASCADE_ARMS[0]
        for arm in CASCADE_ARMS:
            score, bonus, p_mean = 0.0, 0.0, 0.0
            if self._dims_ok(arm, d) and self.n[arm] > 0:
                A = self.A[arm]
                b = self.b[arm]
                try:
                    inv = _mat_inv(A)
                    w = [sum(inv[i][j] * b[j] for j in range(d)) for i in range(d)]
                    p_mean = sum(w[i] * x[i] for i in range(d))
                    xA = [sum(x[i] * inv[i][j] for i in range(d)) for j in range(d)]
                    u = math.sqrt(max(sum(xA[j] * x[j] for j in range(d)), 0.0))
                    if arm == "teacher_direct":  # 探索加权修正：红利只给教师臂
                        bonus = alpha * u
                    score = p_mean + bonus
                except (ValueError, ZeroDivisionError):
                    score, p_mean, bonus = 0.0, 0.0, alpha if arm == "teacher_direct" else 0.0
            elif arm == "teacher_direct":
                bonus = alpha  # 冷启动：无数据 → 教师臂不确定性最大，天然先探索教师
                score = bonus
            out["scores"][arm] = round(score, 4)
            out["bonus"][arm] = round(bonus, 4)
            out["p_mean"][arm] = round(p_mean, 4)
            if score > best:
                best, best_arm = score, arm
        out["arm"] = best_arm
        out["method"] = "linucb_cascade"
        out["tau"] = self.tau
        out["alpha"] = alpha
        return out

    def update(self, arm: str, x: list[float], reward: float) -> None:
        """A += xxᵀ, b += reward·x。reward=0 的不可观察样本只收缩 A 不动 b。

        ledger-only 臂（cache_hit）同样可回流记账，但 select 不迭代它。"""
        if arm not in CASCADE_LEDGER_ARMS:
            return
        d = len(x)
        A = self.A.get(arm)
        if not self._dims_ok(arm, d):
            A = [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]
            self.A[arm] = A
            self.b[arm] = [0.0] * d
        for i in range(d):
            for j in range(d):
                A[i][j] += x[i] * x[j]
        self.b[arm] = [bi + reward * xi for bi, xi in zip(self.b[arm], x)]
        self.n[arm] = self.n.get(arm, 0) + 1
        self._save()


_CASCADE: _CascadeLinUCB | None = None


def _cascade() -> _CascadeLinUCB:
    global _CASCADE
    if _CASCADE is None:
        _CASCADE = _CascadeLinUCB()
    return _CASCADE


def cascade_select(task: dict, alpha: float | None = None) -> dict[str, Any]:
    """student_first vs teacher_direct 决策（供 mw_plan_student propose 响应）。"""
    try:
        return _cascade().select(cascade_features(task), alpha=alpha)
    except Exception as e:
        return {"arm": "student_first", "method": "fallback", "error": str(e),
                "note": "路由器故障回落 student-first（学生提案本身有 validate+dry_run 门控）"}


def cascade_update(arm: str, reward: float, task: dict) -> dict[str, Any]:
    """奖励回流（来自 plan_student.record_feedback 的真值循环）。"""
    try:
        c = _cascade()
        c.update(arm, cascade_features(task), float(reward))
        return {"ok": True, "arm": arm, "reward": round(float(reward), 4),
                "samples": dict(c.n), "tau": c.tau}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- S2 联动：version_rebase 漂移事件 → 路由状态衰减 + α 提升（评测 S2 实证驱动）---
# 评测结论（tools/eval_cascade_stream.py）：小 α 在 abrupt swap 流塌缩回纯学生；
# 衰减 A/b 后 A⁻¹ 变大 → 教师臂不确定性红利 sqrt(xᵀA⁻¹x) 自动回升，无需硬重置丢形状。
CASCADE_DECAY_FACTOR = 0.3      # 漂移期保留 30% 历史信息
CASCADE_ALPHA_BOOST = 2.0       # α 提升倍数
CASCADE_ALPHA_MAX = 0.6         # α 封顶
CASCADE_DECAY_MIN_SAMPLES = 10  # 样本不足（本就在探索期）只提 α，不缩 A/b


def cascade_decay(factor: float = CASCADE_DECAY_FACTOR,
                  alpha_boost: float = CASCADE_ALPHA_BOOST,
                  reason: str = "version_rebase") -> dict[str, Any]:
    """版本漂移后的路由状态衰减（S2 观测落地，绝不阻塞、绝不硬重置）。

    A/b 按 factor 缩放（正定性保持）：探索红利自动回升；n 同步衰减降低稳态自信；
    alpha = min(alpha * boost, MAX)；样本 < MIN 时只提 α。事件写入状态供 brief 报告。
    """
    c = _cascade()
    total = sum(c.n.values())
    decayed: list[str] = []
    if total >= CASCADE_DECAY_MIN_SAMPLES:
        for arm in CASCADE_ARMS:
            m = c.A.get(arm)
            if isinstance(m, list) and m and all(isinstance(r, list) for r in m):
                c.A[arm] = [[v * factor for v in row] for row in m]
                if arm in c.b:
                    c.b[arm] = [v * factor for v in c.b[arm]]
                c.n[arm] = int(c.n.get(arm, 0) * factor)
                decayed.append(arm)
    old_alpha = c.alpha
    c.alpha = min(c.alpha * alpha_boost, CASCADE_ALPHA_MAX)
    c.last_rebase = {"ts": round(time.time(), 3), "reason": reason,
                     "factor": factor, "decayed_arms": decayed,
                     "samples_before": total,
                     "alpha": [round(old_alpha, 4), round(c.alpha, 4)]}
    c._save()
    return {"ok": True, "decayed_arms": decayed, "samples_before": total,
            "alpha": c.last_rebase["alpha"], "tau": c.tau,
            "note": "路由已进入漂移期：教师臂探索红利回升，稳态自信衰减"}


def cascade_stats() -> dict[str, Any]:
    """brief.routing 的 cascade 节：臂计数、τ、最近决策状态摘要。"""
    try:
        c = _cascade()
        return {"arms": dict(c.n), "tau": c.tau, "alpha": c.alpha,
                "last_rebase": c.last_rebase, "vocab_drift": c.vocab_drift,
                "state": str(CASCADE_STATE_PATH),
                "method": "linucb_cascade（探索红利仅 teacher_direct，论文 arXiv:2612.45373 消融）"}
    except Exception as e:
        return {"error": str(e)}
