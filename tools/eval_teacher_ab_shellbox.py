# -*- coding: utf-8 -*-
"""U-TAB2-01 补样：shell_box 类型的教师 A/B 标注（EV-TAB-2 的 88 任务未覆盖 shell_box）。

- 8 地块各 1 条 shell_box（尺寸/材料逐块变化，避免形状键全同）；
- 类型内交替 flavor（agree 4 / perturb 4）；BATCH=4 → 2 批/条件 → A1,A2,B1,B2 四实例；
- 使用修正后的 TEACHER_SPEC（schema 由 plan_student._TASK_PARAM_KEYS 动态生成，EV-TAB-SPEC）。
输出：runtime/eval/teacher_ab_shellbox/{prompts,outputs,manifest.json}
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
from eval_teacher_ab import TEACHER_SPEC, _perturb  # noqa: E402

OUT = REPO / "runtime" / "eval" / "teacher_ab_shellbox"
BATCH = 4


def _shell_box_tasks() -> list[dict]:
    rng = random.Random(20270102)
    tasks: list[dict] = []
    for i in range(8):
        ox, oz = -150 + (i % 4) * 40, -150 + (i // 4) * 40
        tasks.append({
            "task": "shell_box",
            "params": {
                "origin": [ox + 2 + rng.randrange(0, 3), 7, oz + 2 + rng.randrange(0, 3)],
                "dx": rng.randrange(3, 6),
                "dy": rng.randrange(2, 4),
                "dz": rng.randrange(3, 6),
                "blockid": 605 if i % 2 == 0 else 410,
            },
        })
    return tasks


def build() -> None:
    (OUT / "prompts").mkdir(parents=True, exist_ok=True)
    (OUT / "outputs").mkdir(parents=True, exist_ok=True)

    tasks = _shell_box_tasks()
    manifest = {"spec": TEACHER_SPEC, "n_tasks": len(tasks), "batch": BATCH, "items": []}
    for idx, t in enumerate(tasks):
        gold = plan_student.propose(json.loads(json.dumps(t)))["plan"]
        flavor = "agree" if idx % 2 == 0 else "perturb"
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
            parts.append('\n按规范输出 JSON 写入文件 runtime/eval/teacher_ab_shellbox/outputs/'
                         f'{cond}{b + 1}.json（UTF-8，内容仅一个 JSON 对象）。')
            (OUT / "prompts" / f"{cond}{b + 1}.txt").write_text("\n".join(parts), encoding="utf-8")

    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    fl = {f: sum(1 for i in items if i["flavor"] == f) for f in ("agree", "perturb")}
    print(f"tasks={len(items)} flavors={fl} batches/cond={n_batches}")
    for p in sorted((OUT / "prompts").iterdir()):
        print(f"  {p.name}: {p.stat().st_size} bytes")


if __name__ == "__main__":
    build()
