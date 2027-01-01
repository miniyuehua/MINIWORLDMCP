"""D0 数据集生成器：结构化任务模板 × 参数网格 → 金标 Plan IR 训练数据。

蒸馏管线第一步（用户拍板 2027-01-02）：学生网络学**组合**不学 API 事实、
不学自然语言——输入是结构化任务描述符（枚举+参数槽），输出是封闭 op 词表
序列，数值由本生成器的确定性代码填槽（模板填充混合架构）。

教师标注在此为程序化组合规则（来自真机基准与 skills 配方）；后续 LLM 教师
（云端大模型）标注的是组合多样性扩展，接口与本文件输出一致。

输出：
- runtime/training/plans_dataset.jsonl  每行 {"task": {...}, "plan": [...], "split": "train|val"}
- runtime/training/vocab.json           学生网络的输出词表与输入 schema

用法（任意有 stdlib 的 python）：python tools/gen_plan_dataset.py [--per-template N] [--seed S]
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "runtime" / "training"

# 学生输入 schema：结构化任务描述符（零自然语言；枚举 task type + 参数槽）
TASK_TYPES = ["wall", "platform", "shell_box", "pillar_row", "cleanup_region"]

# 输出词表：封闭 op 集 + 参数键（与 minworld_mcp/plans.py OP_SPECS 对齐）
OP_VOCAB = ["block_fill", "block_write", "verify_blocks", "model_import", "lua", "scene_commit"]


def _verify_op(origin, dims, blockid, rate=0.02):
    return {"op": "verify_blocks", "origin": list(origin), "dims": list(dims),
            "expect_blockid": int(blockid), "sample_rate": rate}


def tpl_wall(rng):
    axis = rng.choice(["x", "z"])
    origin = [rng.randrange(-500, 500), rng.randrange(10, 60), rng.randrange(-500, 500)]
    length, height, thickness = rng.randrange(4, 64), rng.randrange(2, 12), rng.randrange(1, 3)
    bid = rng.choice([410, 605, 112])
    dims = [length, height, thickness] if axis == "x" else [thickness, height, length]
    plan = [
        {"op": "block_fill", "origin": origin, "dims": dims, "blockid": bid, "id": "wall"},
        _verify_op(origin, dims, bid),
    ]
    task = {"task": "wall", "params": {"origin": origin, "axis": axis,
                                       "length": length, "height": height,
                                       "thickness": thickness, "blockid": bid}}
    return task, plan


def tpl_platform(rng):
    origin = [rng.randrange(-500, 500), rng.randrange(10, 60), rng.randrange(-500, 500)]
    dx, dz = rng.randrange(4, 64), rng.randrange(4, 64)
    bid = rng.choice([410, 605, 112])
    dims = [dx, 1, dz]
    plan = [
        {"op": "block_fill", "origin": origin, "dims": dims, "blockid": bid, "id": "platform"},
        _verify_op(origin, dims, bid, rate=0.01),
        {"op": "scene_commit", "name": f"platform_{rng.randrange(1000)}"},
    ]
    return {"task": "platform", "params": {"origin": origin, "dx": dx, "dz": dz, "blockid": bid}}, plan


def tpl_shell_box(rng):
    origin = [rng.randrange(-300, 300), rng.randrange(10, 50), rng.randrange(-300, 300)]
    dx, dy, dz = rng.randrange(4, 30), rng.randrange(3, 12), rng.randrange(4, 30)
    bid = rng.choice([410, 605])
    x0, y0, z0 = origin
    plan = [
        # 底面与顶面（相邻写块会被引擎合并——学生学到这一点）
        {"op": "block_fill", "origin": origin, "dims": [dx, 1, dz], "blockid": bid, "id": "floor"},
        {"op": "block_fill", "origin": [x0, y0 + dy - 1, z0], "dims": [dx, 1, dz], "blockid": bid, "id": "roof"},
        # 四壁（空心壳）
        {"op": "block_fill", "origin": [x0, y0, z0], "dims": [dx, dy, 1], "blockid": bid, "id": "wall_n"},
        {"op": "block_fill", "origin": [x0, y0, z0 + dz - 1], "dims": [dx, dy, 1], "blockid": bid, "id": "wall_s"},
        {"op": "block_fill", "origin": [x0, y0, z0], "dims": [1, dy, dz], "blockid": bid, "id": "wall_w"},
        {"op": "block_fill", "origin": [x0 + dx - 1, y0, z0], "dims": [1, dy, dz], "blockid": bid, "id": "wall_e"},
        _verify_op([x0, y0, z0], [dx, dy, dz], bid, rate=0.005),
    ]
    return {"task": "shell_box", "params": {"origin": origin, "dx": dx, "dy": dy, "dz": dz,
                                            "blockid": bid}}, plan


def tpl_pillar_row(rng):
    n = rng.randrange(2, 9)
    origin = [rng.randrange(-300, 300), rng.randrange(10, 50), rng.randrange(-300, 300)]
    h = rng.randrange(3, 15)
    gap = rng.randrange(3, 10)
    bid = rng.choice([410, 605, 112])
    plan = [{"op": "block_fill", "origin": [origin[0] + i * gap, origin[1], origin[2]],
             "dims": [1, h, 1], "blockid": bid, "id": f"pillar{i}"} for i in range(n)]
    plan.append(_verify_op(origin, [gap * n, h, 1], bid, rate=0.01))
    return {"task": "pillar_row", "params": {"origin": origin, "count": n, "height": h,
                                             "gap": gap, "blockid": bid}}, plan


def tpl_cleanup_region(rng):
    origin = [rng.randrange(-500, 500), rng.randrange(10, 60), rng.randrange(-500, 500)]
    dx, dy, dz = rng.randrange(2, 40), rng.randrange(1, 6), rng.randrange(2, 40)
    plan = [
        {"op": "block_fill", "origin": origin, "dims": [dx, dy, dz], "blockid": 0, "id": "cleanup"},
        _verify_op(origin, dims := [dx, dy, dz], 0, rate=0.01),
    ]
    return {"task": "cleanup_region", "params": {"origin": origin, "dx": dx, "dy": dy,
                                                 "dz": dz}}, plan


TEMPLATES = {
    "wall": tpl_wall, "platform": tpl_platform, "shell_box": tpl_shell_box,
    "pillar_row": tpl_pillar_row, "cleanup_region": tpl_cleanup_region,
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-template", type=int, default=60)
    ap.add_argument("--seed", type=int, default=20270102)
    ap.add_argument("--val-ratio", type=float, default=0.1)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    samples = []
    for ttype, fn in TEMPLATES.items():
        for _ in range(args.per_template):
            task, plan = fn(rng)
            samples.append({"task": task, "plan": plan,
                            "split": "val" if rng.random() < args.val_ratio else "train"})

    ds_path = OUT_DIR / "plans_dataset.jsonl"
    with ds_path.open("w", encoding="utf-8") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    op_counts: dict[str, int] = {}
    for s in samples:
        for op in s["plan"]:
            op_counts[op["op"]] = op_counts.get(op["op"], 0) + 1
    vocab = {
        "op_vocab": OP_VOCAB,
        "task_types": TASK_TYPES,
        "input_schema": "task={type: enum(task_types), params: {origin:[int,3], dims/length/height/..., blockid:int}} —— 零自然语言",
        "output_schema": "plan=[op tokens...]；数值槽位由确定性代码填入（模板填充混合架构），网络不生成原始数值",
        "param_keys": sorted({k for s in samples for k in s["task"]["params"]}),
        "notes": "API 事实在 minworld_mcp/plans.py OP_SPECS 注册表（version_rebase 跟随），学生只学组合",
    }
    (OUT_DIR / "vocab.json").write_text(json.dumps(vocab, ensure_ascii=False, indent=1), encoding="utf-8")

    n_val = sum(1 for s in samples if s["split"] == "val")
    print(f"dataset: {len(samples)} samples ({len(samples)-n_val} train / {n_val} val) -> {ds_path}")
    print("op distribution:", json.dumps(op_counts, ensure_ascii=False))
    print("avg ops/plan:", round(sum(len(s['plan']) for s in samples) / len(samples), 2))


if __name__ == "__main__":
    main()
