"""D2 ③ 蒸馏 replay buffer：被接受的教师修订/学生提案回流为下一轮训练数据。

方法论来源：arXiv:2612.45373 在线蒸馏（minibatch buffer 触发训练步）——
适配本项目的差异：任务流稀疏（一个会话几十个 plan），344k 小模型全量重训
仅约 36 秒，故**不采用在线 SGD**，改为缓冲触发批量重训 job：
- buffer ≥ RETRIGGER_N 条 → `retrain_hint()` 给出离线重训命令（**绝不进 MCP 进程**，
  torch 只存在于训练 venv，符合训练/服务分工）
- 重训时新旧样本按 MIX_OLD_NEW 比例混合回放（防遗忘的便宜保险；
  封闭词表+模板结构本就不易忘）
- npz 原子替换 + 300 金标回归冒烟由 tools/train_plan_proposer.py --replay 负责

三铁律不变：buffer 存的是（任务描述符 → 金标 Plan IR）结构化对，零自然语言。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
REPLAY_PATH = REPO / "runtime" / "training" / "replay_buffer.jsonl"

# 缓冲触发阈值（b）：buffer 达到该条数（且之后每再增该条数）建议一次重训
RETRIGGER_N = 20
# 重训时 replay 样本与 D0 基础数据集的混合比例上限（replay:base，防遗忘回放）
MIX_OLD_NEW = 0.5

_SOURCES = ("teacher_revision", "student_verified")


def add(task: dict, plan: list[dict], source: str = "teacher_revision") -> dict[str, Any]:
    """一条金标对入 buffer（教师修订 plan 或验证通过的学生提案）。

    封闭词表强制：plan 必须先过 plans.validate_ops（失败 loudly 拒绝，
    绝不让坏数据污染下一轮训练）。失败不阻塞业务。
    """
    if source not in _SOURCES:
        return {"ok": False, "error": f"unknown source {source!r}（{_SOURCES}）"}
    try:
        from . import plans
        plans.validate_ops(plan)
    except Exception as e:
        return {"ok": False, "error": f"plan 未过封闭词表验证，拒绝入 buffer: {e}"}
    rec = {"ts": round(time.time(), 3), "source": source, "task": task, "plan": plan}
    try:
        REPLAY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with REPLAY_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    s = stats()
    return {"ok": True, **s,
            "retrain_hint": retrain_hint() if _should_suggest(s["count"]) else None}


def _should_suggest(count: int) -> bool:
    return count > 0 and count % RETRIGGER_N == 0


def retrain_hint() -> dict[str, str]:
    """缓冲触发：返回离线重训命令（torch 只在训练 venv，MCP 进程绝不执行）。"""
    return {
        "action": "run_offline_retrain",
        "command": "python tools/train_plan_proposer.py --replay",
        "note": (f"buffer≥{RETRIGGER_N} 触发：离线重训（新旧样本按 {MIX_OLD_NEW} 混合回放），"
                 "npz 原子替换 + 300 金标回归冒烟；MCP 进程零 torch"),
    }


def stats() -> dict[str, Any]:
    """buffer 统计（坏行容错）。"""
    if not REPLAY_PATH.exists():
        return {"count": 0, "by_source": {}, "path": str(REPLAY_PATH)}
    n = 0
    by_source: dict[str, int] = {}
    for line in REPLAY_PATH.read_text(encoding="utf-8").splitlines()[-5000:]:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        n += 1
        by_source[rec.get("source", "?")] = by_source.get(rec.get("source", "?"), 0) + 1
    return {"count": n, "by_source": by_source, "path": str(REPLAY_PATH),
            "retrigger_n": RETRIGGER_N, "mix_old_new": MIX_OLD_NEW}


# buffer 解析指纹缓存（EV-CACHE-2 剖析）：教师范例查询每次全量重读 ~1ms；
# append 改 mtime_ns/size → 自动失效重解析（与 route_learner._parse_ledger 同模式）
_BUF_CACHE: dict[str, Any] = {"fp": None, "recs": None}


def _load_buffer() -> list[dict]:
    try:
        st = REPLAY_PATH.stat()
        fp = (st.st_mtime_ns, st.st_size)
    except Exception:
        return []
    if _BUF_CACHE["fp"] == fp and _BUF_CACHE["recs"] is not None:
        return _BUF_CACHE["recs"]
    recs: list[dict] = []
    try:
        for line in REPLAY_PATH.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec.get("task"), dict) and isinstance(rec.get("plan"), list):
                recs.append(rec)
    except Exception:
        return []
    _BUF_CACHE["fp"], _BUF_CACHE["recs"] = fp, recs
    return recs


def load() -> list[dict]:
    """重训脚本用：读出全部有效样本（坏行跳过）。"""
    return list(_load_buffer())


def exemplars(task: dict, k: int = 3) -> list[dict[str, Any]]:
    """与 task 最相似的 k 条真值对（task→完整 Plan IR，教师 few-shot 最高信任层）。

    replay 存的是验证过的金标对——比 plan_cache 骨架更适合做教师标注范例。
    相似度复用 plan_cache.task_similarity（确定性，零 embedding）。失败静默返回空。"""
    try:
        from . import plan_cache
        out = []
        for rec in _load_buffer():
            t = rec.get("task")
            if not isinstance(t, dict):
                continue
            out.append({"task": t, "plan": rec.get("plan"), "source": rec.get("source"),
                        "ts": rec.get("ts"),
                        "score": round(plan_cache.task_similarity(task, t) + 1.0, 4),
                        "origin_src": "replay_verified"})  # +1.0 真值信任加权
        out.sort(key=lambda e: -e["score"])
        return out[:max(int(k), 0)]
    except Exception:
        return []


def clear() -> dict[str, Any]:
    """重训成功消化后清空 buffer（原子替换防半写）。"""
    n = stats()["count"]
    if REPLAY_PATH.exists():
        tmp = REPLAY_PATH.with_suffix(".tmp")
        tmp.write_text("", encoding="utf-8")
        tmp.replace(REPLAY_PATH)
    return {"ok": True, "cleared": n}
