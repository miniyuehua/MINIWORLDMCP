"""形状键计划缓存（EV-CACHE-1 实测驱动）：内存热层 + 磁盘持久层。

实测结论（tools/eval_cache_hitrate.py，runtime/eval/cache_hitrate.json）：
- 精确键（含 origin）只在重试场景有效（W3 60%，建造负载 ~0-7%）；
- 形状键（task_type + params 剥 origin）三负载族加权命中 60.1%，程序化建造稳态 ~91%；
- **全部形状命中上骨架一致 1.0 + 平移等价 1.0**——同形状任务的网络骨架与 origin
  无关，形状键缓存可跳过学生前向、复用骨架走确定性重组（compose_plan）。

设计（对齐既有纪律）：
- 缓存内容是 **op 骨架**（纯结构，无数值槽），不是完整计划——数值仍由组合引擎
  从实际 params 确定性填入（三铁律之二），平移等价实测保证语义精确。
- 失效语义：
  1. 学生重训（npz 内容哈希变化）→ 整表失效（骨架分布可能漂移，vocab_drift 同源）；
  2. version_rebase verdict != no_module_change → invalidate()（tools/version_rebase.py
     钩子；保守但自愈——缓存一个会话内自然回填）；
  3. 跨进程一致性：get 前检查文件 mtime，外部进程（version_rebase / 教师侧策展）
     改写缓存文件后，运行中的 MCP 进程无需重启即可感知。
- 缓存命中在级联路由中 **独立记账**（arm=cache_hit，ledger-only，select 永不推荐），
  防止污染 student_first / teacher_direct 臂的奖励统计。
- 故障绝不阻塞业务：磁盘/哈希任何异常静默回落正常前向路径（与 route_learner 同纪律）。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR

CACHE_PATH = RUNTIME_DIR / "plan_cache.json"
CACHE_VERSION = 1


def shape_key(task: dict) -> str:
    """形状键 = task_type + 规范化 params（剥 origin，其余全保留，排序 JSON）。

    origin 剥离的依据：EV-CACHE-1 实测骨架一致 1.0——同形状不同位置的
    网络骨架完全相同。blockid/axis/尺寸等其余参数全部进键（改变计划语义）。"""
    if not isinstance(task, dict) or "task" not in task:
        raise ValueError("shape_key: task 必须是 {task, params} 结构化描述符")
    p = task.get("params") or {}
    if not isinstance(p, dict):
        raise ValueError("shape_key: params 必须是 dict")
    shape_params = {k: v for k, v in p.items() if k != "origin"}
    return json.dumps([task["task"], shape_params], sort_keys=True, ensure_ascii=False)


# 学生权重指纹（npz 内容 sha256 前 16 位），按 (路径, size, mtime) 缓存避免重复读盘
_SH_CACHE: tuple[tuple, str] | None = None


def student_hash() -> str | None:
    """当前学生权重内容指纹；权重缺失 → None（缓存停用）。惰性导入避免环。"""
    global _SH_CACHE
    try:
        from .plan_student import NPZ_PATH  # 延迟导入：plan_student 顶层导入本模块
        if not NPZ_PATH.exists():
            return None
        st = NPZ_PATH.stat()
        key = (str(NPZ_PATH), st.st_size, st.st_mtime)
        if _SH_CACHE is not None and _SH_CACHE[0] == key:
            return _SH_CACHE[1]
        h = hashlib.sha256(NPZ_PATH.read_bytes()).hexdigest()[:16]
        _SH_CACHE = (key, h)
        return h
    except Exception:
        return None


class _Cache:
    """缓存文档：{"version", "student_hash", "entries": {shape_key: entry}, "invalidated"}。

    entry = {"skeleton": [...], "source", "ts", "hits"}。原子替换落盘
    （与 cascade_router.json 同模式）；mtime 监视实现跨进程感知。"""

    def __init__(self) -> None:
        self.doc: dict[str, Any] = {"version": CACHE_VERSION, "student_hash": None,
                                    "entries": {}, "invalidated": None}
        self.mtime: float | None = None

    def _sync(self) -> None:
        """磁盘文件被外部进程改写（版本重算失效钩子 / 人工策展）→ 重新加载。"""
        try:
            mt = CACHE_PATH.stat().st_mtime if CACHE_PATH.exists() else None
            if mt != self.mtime:
                if mt is not None:
                    self._load()
                else:
                    self.mtime = None
        except Exception:
            pass

    def _load(self) -> None:
        try:
            d = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or d.get("version") != CACHE_VERSION:
                return  # 版本不符 → 保留内存态，下次 put 覆盖
            self.doc = d
            self.mtime = CACHE_PATH.stat().st_mtime
        except Exception:
            pass  # 损坏 → 冷启动重建，绝不阻塞

    def _save(self) -> None:
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.doc, ensure_ascii=False), encoding="utf-8")
            tmp.replace(CACHE_PATH)
            self.mtime = CACHE_PATH.stat().st_mtime
        except Exception:
            pass


_STATE: _Cache | None = None


def _state() -> _Cache:
    global _STATE
    if _STATE is None:
        _STATE = _Cache()
    return _STATE


def _reset() -> None:
    """测试隔离钩子（单例 + mtime 状态全清）。"""
    global _STATE
    _STATE = None


def get_skeleton(task: dict) -> tuple[list, dict] | None:
    """形状键查询：命中返回 (骨架, {shape_key_hits})；未命中/停用返回 None。

    学生重训（哈希不匹配）→ 整表惰性失效并重绑当前指纹。坏任务描述符
    loudly 抛 ValueError（与 propose 的封闭词表拒绝同语义）。"""
    try:
        st = _state()
        st._sync()
        cur = student_hash()
        if cur is None:
            return None  # 无权重指纹 → 缓存停用（防御：正常 propose 本就先建运行时）
        if st.doc.get("student_hash") != cur:
            st.doc["entries"] = {}
            st.doc["student_hash"] = cur
            st._save()
            return None
        ent = st.doc.get("entries", {}).get(shape_key(task))
        if not isinstance(ent, dict) or not isinstance(ent.get("skeleton"), list) \
                or not ent["skeleton"]:
            return None
        ent["hits"] = int(ent.get("hits", 0)) + 1
        return ent["skeleton"], {"shape_key_hits": ent["hits"]}
    except ValueError:
        raise
    except Exception:
        return None


def put_skeleton(task: dict, skeleton: list, source: str = "student_forward") -> None:
    """登记形状键 → 骨架。哈希不匹配（重训）先整表失效再写。失败静默。

    同时存 example_task（首见任务描述符）供教师 few-shot 范例库取用。"""
    try:
        st = _state()
        st._sync()
        cur = student_hash()
        if cur is None or not isinstance(skeleton, list) or not skeleton:
            return
        if st.doc.get("student_hash") != cur:
            st.doc["entries"] = {}
            st.doc["student_hash"] = cur
        st.doc["entries"][shape_key(task)] = {
            "skeleton": skeleton, "source": source,
            "example_task": json.loads(json.dumps(task)),
            "ts": round(time.time(), 3), "hits": 0}
        st._save()
    except Exception:
        pass


def drop_skeleton(task: dict) -> bool:
    """删除单个形状键条目（EV-STAIR-VALIDATE 自愈：缓存骨架未通过组合护栏时清除）。失败静默。"""
    try:
        st = _state()
        st._sync()
        ent = st.doc.get("entries", {})
        k = shape_key(task)
        if k in ent:
            del ent[k]
            st._save()
            return True
    except Exception:
        pass
    return False


# ------------------------------------------------------- 教师 few-shot 范例库

def task_similarity(a: dict, b: dict) -> float:
    """结构化任务描述符确定性相似度（零 embedding，封闭词表世界不需要）。

    = 类型相等(2.0) + 参数键 Jaccard(0..1) + blockid 相等(0.5) + 共享数值键
    归一化接近度均值(0..1)。origin 不参与（形状键语义）。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return 0.0
    score = 2.0 if a.get("task") == b.get("task") else 0.0
    pa = {k: v for k, v in (a.get("params") or {}).items() if k != "origin"} \
        if isinstance(a.get("params"), dict) else {}
    pb = {k: v for k, v in (b.get("params") or {}).items() if k != "origin"} \
        if isinstance(b.get("params"), dict) else {}
    keys = set(pa) | set(pb)
    if keys:
        score += len(set(pa) & set(pb)) / len(keys)
    if pa.get("blockid") is not None and pa.get("blockid") == pb.get("blockid"):
        score += 0.5
    num_a, num_b, n = [], [], 0
    for k in set(pa) & set(pb):
        va, vb = pa[k], pb[k]
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)) \
                and not isinstance(va, bool):
            num_a.append(va)
            num_b.append(vb)
            n += 1
    if n:
        close = sum(1.0 - min(abs(x - y) / max(abs(x), abs(y), 1.0), 1.0)
                    for x, y in zip(num_a, num_b)) / n
        score += close
    return round(score, 4)


def exemplars(task: dict, k: int = 3) -> list[dict[str, Any]]:
    """与 task 最相似的 k 个缓存范例（同类型优先，确定性排序）。

    返回项：{"task": example_task, "skeleton", "hits", "source", "score",
    "origin_src": "plan_cache"}。无 example_task 的旧条目跳过；坏任务 loudly。"""
    shape_key(task)  # 任务描述符校验（loudly）
    out: list[dict[str, Any]] = []
    try:
        st = _state()
        st._sync()
        for ent in st.doc.get("entries", {}).values():
            if not isinstance(ent, dict) or not isinstance(ent.get("example_task"), dict):
                continue  # 旧 schema 条目（无 example_task）不参与
            out.append({"task": ent["example_task"], "skeleton": ent.get("skeleton"),
                        "hits": ent.get("hits", 0), "source": ent.get("source"),
                        "score": task_similarity(task, ent["example_task"]),
                        "origin_src": "plan_cache"})
    except Exception:
        pass
    out.sort(key=lambda e: -e["score"])
    return out[:max(int(k), 0)]


def invalidate(reason: str = "manual") -> dict[str, Any]:
    """整表失效（version_rebase 钩子 / 人工策展）。事件持久化供 brief 报告。"""
    try:
        st = _state()
        st._sync()
        cleared = len(st.doc.get("entries", {}))
        st.doc["entries"] = {}
        st.doc["student_hash"] = None  # 下次 put 重新绑定当前权重指纹
        st.doc["invalidated"] = {"ts": round(time.time(), 3), "reason": reason,
                                 "cleared": cleared}
        st._save()
        return {"ok": True, "cleared": cleared, "reason": reason,
                "path": str(CACHE_PATH)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def stats() -> dict[str, Any]:
    """缓存账本（供 brief.routing.plan_cache 与 mw_plan_student info）。"""
    try:
        st = _state()
        st._sync()
        entries = st.doc.get("entries", {})
        hits = sum(int(e.get("hits", 0)) for e in entries.values() if isinstance(e, dict))
        cur = student_hash()
        return {"enabled": cur is not None,
                "entries": len(entries) if isinstance(entries, dict) else 0,
                "total_hits": hits,
                "student_hash": cur,
                "student_hash_bound": st.doc.get("student_hash"),
                "invalidated": st.doc.get("invalidated"),
                "path": str(CACHE_PATH),
                "key": "shape_key = task_type + params 剥 origin（EV-CACHE-1 实测）"}
    except Exception as e:
        return {"error": str(e)}
