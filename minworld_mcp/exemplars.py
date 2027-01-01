"""教师 few-shot 范例库（EV-CACHE-2 延伸）：缓存 + replay 双源合并的范例查询。

"教师也可以阅读"的兑现：teacher_direct 臂被调用时，教师（云端 LLM）把与本任务
最相似的已验证 (task → Plan IR) 对作为 few-shot 上下文，提升标注一致性、
降低教师产出与学生分布的漂移。零自然语言——范例本身就是结构化对。

双源与信任层级（确定性排序，无 embedding）：
1. replay_verified：replay buffer 真值对（教师修订/验证通过的学生提案，
   完整 Plan IR）——信任加权 +1.0；
2. plan_cache：形状键缓存条目（example_task + op 骨架）——结构覆盖面广
   （每次 propose 都回填），但未经执行验证，无信任加权。

相似度：plan_cache.task_similarity（类型相等 + 键 Jaccard + blockid + 数值接近度）。
消费入口：
- plan_student.propose 响应在 router 建议 teacher_direct 时自动附 teacher_exemplars；
- mw_plan_student mode=exemplars 显式查询。
"""

from __future__ import annotations

from typing import Any


def for_task(task: dict, k: int = 3) -> dict[str, Any]:
    """合并双源范例，按相似度降序取 top-k（故障绝不阻塞，返回空集）。"""
    merged: list[dict[str, Any]] = []
    try:
        from . import replay
        merged.extend(replay.exemplars(task, k=max(k, 3)))
    except Exception:
        pass
    try:
        from . import plan_cache
        merged.extend(plan_cache.exemplars(task, k=max(k, 3)))
    except Exception:
        pass
    merged.sort(key=lambda e: -e.get("score", 0.0))
    return {"ok": True, "task": task, "k": k,
            "exemplars": merged[:max(int(k), 0)],
            "note": ("教师标注一致性 few-shot：replay_verified=验证过金标全计划"
                     "（最高信任），plan_cache=缓存骨架（结构参考）；照抄数值槽"
                     "前先确认 origin/blockid 与当前任务一致")}
