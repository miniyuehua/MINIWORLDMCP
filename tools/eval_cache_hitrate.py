"""缓存命中率实测：真实负载族回放 → 精确键 / 形状键双粒度命中率。

动机（EV-CACHE-1）：plan cache 的价值取决于任务描述符重复度。本工具用三个
贴近智能体自动建图真实行为的负载族回放，驱动**真实学生前向**
（plan_student.propose，纯计算不写块），实测：

- **精确键命中率**：(task_type, params 全量含 origin) 首见后重复
- **形状键命中率**：(task_type, params 剥 origin) 复用——同一形状在不同位置重建
- **形状命中可靠性**：对每个形状命中，实际跑学生前向并校验
  ① 骨架一致（op 序列 + id 序列与首见任务相同）
  ② 平移等价（两 plan 仅 origin 派生坐标差一个常向量，其余字段全等）
  → ①②全真 = 形状级缓存语义成立（跳过网络前向、复用骨架重组）。

负载族设计（对应真实会话形态）：
- W1 village_build：程序化重复建造——8 地块 × 统一户型（cleanup+双墙+4 角塔+
  平台+柱阵+阶梯+内填），混合 12 个探索式独特任务 + 8 个精确重做（verify 失败重试语义）
- W2 exploration：探索式建图——60 个形状/位置基本唯一的任务
- W3 maintenance：修复重做会话——6 站点 × (清理+重建) 精确重试 2~3 轮

用法（任意有 python 的环境，MCP 进程外；需已训练的 runtime/training/plan_student.npz）：
  python tools/eval_cache_hitrate.py              # 全负载族
  python tools/eval_cache_hitrate.py --seed 42    # 换随机种子（探索参数）

输出：stdout 报告 + runtime/eval/cache_hitrate.json。
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from minworld_mcp import plan_student  # noqa: E402

OUT_PATH = REPO / "runtime" / "eval" / "cache_hitrate.json"

BLOCKID_MAIN = 605   # 村庄主材
BLOCKID_ALT = 410    # 探索用副材


# ---------------------------------------------------------------- 任务工厂

def _t(ttype: str, **params: Any) -> dict:
    return {"task": ttype, "params": params}


def _plot(plot_i: int, rng: random.Random) -> list[dict]:
    """一个地块的标准户型：所有地块同形状（形状键跨地块命中）。"""
    ox, oz = -150 + (plot_i % 4) * 40, -150 + (plot_i // 4) * 40
    oy = 7
    base = dict(blockid=BLOCKID_MAIN)
    tasks = [
        _t("cleanup_region", origin=[ox + 1, oy, oz + 1], dx=6, dy=2, dz=6, **base),
        _t("wall", origin=[ox, oy, oz], axis="x", length=8, height=3, thickness=1, **base),
        _t("wall", origin=[ox, oy, oz], axis="z", length=8, height=3, thickness=1, **base),
        _t("tower", origin=[ox, oy, oz], height=4, **base),          # 4 角塔同形状
        _t("tower", origin=[ox + 7, oy, oz], height=4, **base),
        _t("tower", origin=[ox, oy, oz + 7], height=4, **base),
        _t("tower", origin=[ox + 7, oy, oz + 7], height=4, **base),
        _t("platform", origin=[ox + 1, oy, oz + 1], dx=6, dz=6, **base),
        _t("pillar_row", origin=[ox + 2, oy, oz + 8], count=3, gap=2, height=3, **base),
        _t("stair_row", origin=[ox + 8, oy, oz + 2], count=3, gap=2, **base),
        _t("box_fill", origin=[ox + 2, oy, oz + 2], dx=3, dy=1, dz=3, **base),
    ]
    return tasks


def _explore(rng: random.Random, i: int) -> dict:
    """探索式任务：形状与位置基本唯一（低重复来源）。"""
    o = [rng.randrange(-180, 180), rng.randrange(6, 20), rng.randrange(-180, 180)]
    bid = rng.choice([BLOCKID_MAIN, BLOCKID_ALT])
    ttype = plan_student.TASK_TYPES[rng.randrange(len(plan_student.TASK_TYPES))]
    params: dict = {"origin": o, "blockid": bid}
    if ttype == "wall":
        params.update(axis=rng.choice(["x", "z"]), length=rng.randrange(3, 10),
                      height=rng.randrange(2, 5), thickness=1)
    elif ttype == "platform":
        params.update(dx=rng.randrange(2, 7), dz=rng.randrange(2, 7))
    elif ttype == "shell_box":
        params.update(dx=rng.randrange(3, 7), dy=rng.randrange(2, 4), dz=rng.randrange(3, 7))
    elif ttype == "pillar_row":
        params.update(count=rng.randrange(2, 6), gap=rng.randrange(2, 5),
                      height=rng.randrange(2, 5))
    elif ttype == "box_fill":
        params.update(dx=rng.randrange(2, 6), dy=rng.randrange(1, 4), dz=rng.randrange(2, 6))
    elif ttype == "tower":
        params.update(height=rng.randrange(2, 9))
    elif ttype == "stair_row":
        params.update(count=rng.randrange(2, 6), gap=rng.randrange(1, 4))
    else:  # cleanup_region
        params.update(dx=rng.randrange(2, 5), dy=rng.randrange(1, 3), dz=rng.randrange(2, 5))
    return _t(ttype, **params)


def workload_village(rng: random.Random) -> list[dict]:
    """W1：8 地块程序化建造 + 12 探索 + 8 精确重做（verify 失败重试语义）。"""
    stream: list[dict] = []
    for i in range(8):
        stream.extend(_plot(i, rng))
    stream.extend(_explore(rng, i) for i in range(12))
    # 精确重做：从已建任务里抽 8 个原样重发（智能体重试/重建语义）
    stream.extend(json.loads(json.dumps(stream[rng.randrange(len(_plot(0, rng)) * 8)]))
                  for _ in range(8))
    return stream


def workload_exploration(rng: random.Random) -> list[dict]:
    """W2：60 个探索式任务（形状基本唯一）。"""
    return [_explore(rng, i) for i in range(60)]


def workload_maintenance(rng: random.Random) -> list[dict]:
    """W3：6 站点 × (清理+重建) 精确重试 2~3 轮（修复会话语义）。"""
    stream: list[dict] = []
    for site in range(6):
        ox, oz = 100 + site * 30, 100 + site * 30
        bid = BLOCKID_MAIN if site % 2 else BLOCKID_ALT
        pair = [
            _t("cleanup_region", origin=[ox, 7, oz], dx=5, dy=2, dz=5, blockid=bid),
            _t("wall", origin=[ox, 7, oz], axis="x", length=5, height=2,
               thickness=1, blockid=bid),
        ]
        for _ in range(2 + site % 2):   # 2~3 轮精确重试
            stream.extend(json.loads(json.dumps(t)) for t in pair)
    return stream


WORKLOADS = {
    "W1_village_build": workload_village,
    "W2_exploration": workload_exploration,
    "W3_maintenance": workload_maintenance,
}


# ---------------------------------------------------------------- 命中率测量

def _keys(task: dict) -> tuple[str, str]:
    """(精确键, 形状键)。键 = task_type + 规范化 params JSON（排序）。"""
    p = dict(task.get("params", {}))
    exact = json.dumps([task["task"], p], sort_keys=True, ensure_ascii=False)
    shape_p = {k: v for k, v in p.items() if k != "origin"}
    shape = json.dumps([task["task"], shape_p], sort_keys=True, ensure_ascii=False)
    return exact, shape


def _skeleton_of(plan: list[dict]) -> list:
    return [(op.get("op"), op.get("id")) for op in plan]


def _shift_equiv(plan_a: list[dict], plan_b: list[dict],
                 origin_a: list[int], origin_b: list[int]) -> bool:
    """平移等价：仅 origin 派生坐标差一个常向量，其余字段全等。

    scene_commit 无 origin（name 为任务哈希，排除）。
    """
    if len(plan_a) != len(plan_b):
        return False
    shift = [b - a for a, b in zip(origin_a, origin_b)]
    for oa, ob in zip(plan_a, plan_b):
        da = {k: v for k, v in oa.items() if k not in ("name", "origin")}
        db = {k: v for k, v in ob.items() if k not in ("name", "origin")}
        if da != db:
            return False
        if "origin" in oa or "origin" in ob:
            if "origin" not in oa or "origin" not in ob:
                return False
            if [x + s for x, s in zip(oa["origin"], shift)] != ob["origin"]:
                return False
    return True


def measure(stream: list[dict], trace_every: int = 0) -> dict[str, Any]:
    exact_seen: dict[str, dict] = {}
    shape_seen: dict[str, dict] = {}
    n = exact_hits = shape_hits = 0
    skel_agree = shift_ok = 0
    via_counts: dict[str, int] = {}
    by_type: dict[str, dict[str, int]] = {}
    trace: list[dict] = []
    t0 = time.perf_counter()
    for task in stream:
        ttype = task["task"]
        bt = by_type.setdefault(ttype, {"n": 0, "exact_hit": 0, "shape_hit": 0,
                                        "skel_agree": 0, "shift_ok": 0})
        bt["n"] += 1
        n += 1
        res = plan_student.propose(task)
        plan = res["plan"]
        via_counts[res.get("via", "?")] = via_counts.get(res.get("via", "?"), 0) + 1
        exact, shape = _keys(task)
        is_hit = exact in exact_seen
        bt["exact_hit"] += is_hit
        exact_hits += is_hit
        if not is_hit:
            exact_seen[exact] = {"task": task, "plan": plan}
        if shape in shape_seen:
            shape_hits += 1
            bt["shape_hit"] += 1
            first = shape_seen[shape]
            if _skeleton_of(plan) == _skeleton_of(first["plan"]):
                skel_agree += 1
                bt["skel_agree"] += 1
            if _shift_equiv(first["plan"], plan, first["task"]["params"]["origin"],
                            task["params"]["origin"]):
                shift_ok += 1
                bt["shift_ok"] += 1
        else:
            shape_seen[shape] = {"task": task, "plan": plan}
        if trace_every and n % trace_every == 0:
            trace.append({"at_task": n, "exact_hit_rate": round(exact_hits / n, 4),
                          "shape_hit_rate": round(shape_hits / n, 4)})
    wall_ms = (time.perf_counter() - t0) * 1000 / max(n, 1)
    return {
        "n_tasks": n,
        "unique_exact": n - exact_hits,
        "unique_shape": n - shape_hits,
        "exact_hit_rate": round(exact_hits / n, 4),
        "shape_hit_rate": round(shape_hits / n, 4),
        "skeleton_agreement_on_shape_hits": round(skel_agree / shape_hits, 4) if shape_hits else None,
        "shift_equivalence_on_shape_hits": round(shift_ok / shape_hits, 4) if shape_hits else None,
        "mean_propose_ms": round(wall_ms, 2),
        "via": via_counts,
        "cache_served_rate": round(via_counts.get("cache_skeleton", 0) / n, 4),
        "by_type": by_type,
        "hit_rate_trace": trace,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="缓存命中率实测（EV-CACHE-1）")
    ap.add_argument("--seed", type=int, default=20270102)
    ap.add_argument("--workload", choices=["all", *WORKLOADS], default="all",
                    help="单负载族深跑（输出逐类型明细+累计命中曲线）")
    args = ap.parse_args()
    rng = random.Random(args.seed)
    report: dict[str, Any] = {"seed": args.seed, "workloads": {}}
    selected = WORKLOADS if args.workload == "all" else {args.workload: WORKLOADS[args.workload]}
    for name, gen in selected.items():
        deep = args.workload != "all"
        r = measure(gen(random.Random(args.seed)), trace_every=11 if deep else 0)
        report["workloads"][name] = r
        print(f"\n== {name} ==")
        print(f"  任务数 {r['n_tasks']}  精确键命中率 {r['exact_hit_rate']:.1%}"
              f"  形状键命中率 {r['shape_hit_rate']:.1%}")
        print(f"  形状命中可靠性: 骨架一致 {r['skeleton_agreement_on_shape_hits']}"
              f"  平移等价 {r['shift_equivalence_on_shape_hits']}")
        print(f"  学生前向均值 {r['mean_propose_ms']}ms  缓存实际服务率 {r['cache_served_rate']:.1%}"
              f"  via 分布 {r['via']}")
        if deep:
            print("  -- 逐任务类型 --")
            for tt, d in sorted(r["by_type"].items(), key=lambda x: -x[1]["n"]):
                print(f"    {tt:14s} n={d['n']:3d}  形状命中 {d['shape_hit']:3d}"
                      f" ({d['shape_hit'] / d['n']:.0%})  骨架一致 {d['skel_agree']}"
                      f"  平移等价 {d['shift_ok']}")
            print("  -- 累计形状命中率曲线（预热效应） --")
            for p in r["hit_rate_trace"]:
                print(f"    任务 {p['at_task']:3d}: 形状 {p['shape_hit_rate']:.1%}"
                      f"  精确 {p['exact_hit_rate']:.1%}")
    # 汇总上限估计：三层缓存的推理跳过率（仅全量模式）
    if args.workload == "all":
        w1 = report["workloads"]["W1_village_build"]
        w2 = report["workloads"]["W2_exploration"]
        w3 = report["workloads"]["W3_maintenance"]
        tot = sum(w["n_tasks"] for w in report["workloads"].values())
        blended_shape = sum(w["shape_hit_rate"] * w["n_tasks"] for w in report["workloads"].values()) / tot
        report["summary"] = {
            "blended_shape_hit_rate": round(blended_shape, 4),
            "note": ("blended = 三负载族按任务数加权；形状命中可靠性=1 时，"
                     "形状键缓存可跳过学生网络前向与教师调用（真值计划回流后）"),
        }
        print(f"\n== 汇总 ==\n  三族加权形状命中率: {blended_shape:.1%}  (总任务 {tot})")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"  报告 → {OUT_PATH}")


if __name__ == "__main__":
    main()
