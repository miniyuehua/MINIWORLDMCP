# -*- coding: utf-8 -*-
"""教师 A/B 扩样装置（EV-TAB-2）：全 88 任务 + 重复采样方差设计。

背景：EV-TAB-1 在 16 任务子集上测得 agr A 7% vs B 93%（evt 42 标注）。本轮扩样：
- 全 88 任务（W1 8 地块全量），flavor 按类型内交替（agree/perturb 各 44）；
- 批 11 任务 → 8 批/条件 → 16 个子智能体实例（A1..A8 / B1..B8）；
- 方差估计：第 2 轮重复采样——复用 EV-TAB-1 原 8 个提示词（A1..A4/B1..B4）独立重跑，
  与首轮 outputs 逐任务比对得重复采样一致率（教师实例间方差）。
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

from minworld_mcp import plans, plan_student  # noqa: E402
from minworld_mcp import exemplars as exm  # noqa: E402
from eval_cache_hitrate import _plot  # noqa: E402
from eval_teacher_ab import TEACHER_SPEC, _perturb  # noqa: E402

OUT = REPO / "runtime" / "eval" / "teacher_ab_full"
BATCH = 11


def _all_tasks() -> list[dict]:
    tasks: list[dict] = []
    for i in range(8):
        tasks += _plot(i, random.Random(20270102))
    return tasks


def _interleave_by_type(tasks: list[dict]) -> list[dict]:
    """按类型轮转交错，保证批切片后类型/flavor 混合。"""
    by_type: dict[str, list[dict]] = {}
    for t in tasks:
        by_type.setdefault(t["task"], []).append(t)
    out: list[dict] = []
    pools = {k: list(v) for k, v in by_type.items()}
    while any(pools.values()):
        for k in sorted(pools):
            if pools[k]:
                out.append(pools[k].pop(0))
    return out


def build() -> None:
    (OUT / "prompts").mkdir(parents=True, exist_ok=True)
    (OUT / "outputs").mkdir(parents=True, exist_ok=True)

    tasks = _interleave_by_type(_all_tasks())
    manifest = {"spec": TEACHER_SPEC, "n_tasks": len(tasks), "batch": BATCH, "items": []}
    type_seq: dict[str, int] = {}
    for idx, t in enumerate(tasks):
        gold = plan_student.propose(json.loads(json.dumps(t)))["plan"]
        tt = t["task"]
        k = type_seq.get(tt, 0)
        type_seq[tt] = k + 1
        flavor = "agree" if k % 2 == 0 else "perturb"
        draft = json.loads(json.dumps(gold)) if flavor == "agree" else _perturb(gold)
        plans.validate_ops(draft)
        ex = exm.for_task(json.loads(json.dumps(t)), k=3)
        manifest["items"].append({
            "id": idx + 1, "flavor": flavor, "task": t, "gold": gold,
            "gold_plan_id": plans.plan_id(gold),
            "draft": draft, "draft_plan_id": plans.plan_id(draft),
            "exemplars": ex.get("exemplars", []),
        })

    items = manifest["items"]
    n_batches = (len(items) + BATCH - 1) // BATCH
    for cond in ("A", "B"):
        for b in range(n_batches):
            chunk = items[b * BATCH:(b + 1) * BATCH]
            parts = [TEACHER_SPEC, "\n# 待标注任务\n"]
            for it in chunk:
                parts.append(f"\n[{it['id']}] task={json.dumps(it['task'], ensure_ascii=False)}")
                parts.append(f"draft={json.dumps(it['draft'], ensure_ascii=False)}")
                if cond == "B":
                    parts.append(f"teacher_exemplars={json.dumps(it['exemplars'], ensure_ascii=False)}")
            parts.append('\n按规范输出 JSON 写入文件 runtime/eval/teacher_ab_full/outputs/'
                         f'{cond}{b + 1}.json（UTF-8，内容仅一个 JSON 对象）。')
            (OUT / "prompts" / f"{cond}{b + 1}.txt").write_text("\n".join(parts), encoding="utf-8")

    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    fl = {"agree": sum(1 for i in items if i["flavor"] == "agree"),
          "perturb": sum(1 for i in items if i["flavor"] == "perturb")}
    print(f"tasks={len(items)} flavors={fl} batches/cond={n_batches}")
    for p in sorted((OUT / "prompts").iterdir()):
        print(f"  {p.name}: {p.stat().st_size} bytes")


if __name__ == "__main__":
    build()
