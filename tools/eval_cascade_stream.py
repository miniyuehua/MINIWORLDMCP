"""D2 ④ 级联路由离线流评测：S1/S2/S3 三流族回放 → (teacher_call_rate, agreement) Pareto。

方法论来源：arXiv:2612.45373 的流族设计（S1 均匀 / S2 abrupt swap / S3 incremental）
与 Pareto 主指标。适配本项目：
- **驱动真实路由代码**：minworld_mcp.route_learner.cascade_select/update（LinUCB +
  探索加权修正）与 plan_student._reward_of（奖励表）原样参与，评测的是路由器本身。
- 学生/教师用概率模拟器代替：分布内学生成功率 p_in，漂移区 p_out（模拟版本更新 /
  新模板期）；教师模拟器按「学生本来会对 → 产出与学生一致（多余调用）」的语义生成
  agr，与真实奖励表逐条对齐。
- S2 = version_rebase 事件的类比（路由器真正上班的时刻）；S3 = D2 教师标注新模板
  逐步引入的真实场景。

用法（任意有 python 的环境，MCP 进程外）：
  python tools/eval_cascade_stream.py                # 默认全流族全网格
  python tools/eval_cascade_stream.py --stream S2    # 单流族
  python tools/eval_cascade_stream.py --n 200        # 缩短流长（快跑）

输出：stdout 表格 + runtime/eval/cascade_pareto.json。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from minworld_mcp import route_learner as rl          # noqa: E402
from minworld_mcp.plan_student import TASK_TYPES as TYPES  # noqa: E402  # 单一来源
from minworld_mcp.plan_student import _reward_of      # noqa: E402
P_IN = 0.95      # 分布内学生成功率
P_OUT = 0.55     # 漂移/新模板期学生成功率


def make_task(ttype: str, i: int) -> dict:
    """结构化任务描述符（与训练分布同构，参数确定性变化）。"""
    o = [((i * 17) % 40) - 20, 7, ((i * 31) % 40) - 20]
    params: dict = {"origin": o, "blockid": 410}
    if ttype == "wall":
        params.update(axis="x" if i % 2 else "z", length=3 + i % 5,
                      height=2 + i % 3, thickness=1)
    elif ttype == "platform":
        params.update(dx=2 + i % 4, dz=2 + i % 3)
    elif ttype == "shell_box":
        params.update(dx=3 + i % 3, dy=2 + i % 2, dz=3 + i % 2)
    elif ttype == "pillar_row":
        params.update(count=2 + i % 4, gap=3 + i % 3, height=2 + i % 2)
    elif ttype == "box_fill":
        params.update(dx=3 + i % 4, dy=2 + i % 3, dz=3 + i % 4)
    elif ttype == "tower":
        params.update(height=3 + i % 6)
    elif ttype == "stair_row":
        params.update(count=2 + i % 4, gap=2 + i % 2)
    else:
        params.update(dx=2 + i % 3, dy=1 + i % 2, dz=2 + i % 3)
    return {"task": ttype, "params": params}


def stream_s1(n: int) -> list[dict]:
    """S1 均匀流：五模板均匀。"""
    return [make_task(TYPES[i % 5], i) for i in range(n)]


def stream_s2(n: int) -> list[dict]:
    """S2 abrupt swap：前半 {wall, platform} → 后半 {pillar_row, shell_box}。
    版本更新/任务域切换的类比（路由器价值主要在漂移期）。"""
    out = []
    for i in range(n):
        pool = ["wall", "platform"] if i < n // 2 else ["pillar_row", "shell_box"]
        out.append(make_task(pool[i % 2], i))
    return out


def stream_s3(n: int) -> list[dict]:
    """S3 incremental：新模板逐个引入（教师标注扩数据集的真实场景）。"""
    out = []
    for i in range(n):
        k = min(5, 1 + i * 5 // n)          # 随流推进逐渐解锁类型
        out.append(make_task(TYPES[i % k], i))
    return out


STREAMS = {"S1": stream_s1, "S2": stream_s2, "S3": stream_s3}


def p_student(task: dict, stream: str, i: int, n: int) -> float:
    """模拟学生成功率：S1 分布内 p_in；S2 切换后新类型按漂移期；S3 越晚解锁越新。"""
    ttype = task["task"]
    if stream == "S1":
        return P_IN
    if stream == "S2":
        return P_IN if ttype in ("wall", "platform") else P_OUT
    # S3：类型解锁越晚越新（解锁点 i_unlock ≈ idx * n / 5）
    idx = TYPES.index(ttype)
    if idx == 0:
        return P_IN
    age = i - idx * n // 5
    return P_IN if age > n // 4 else max(P_OUT, P_IN - 0.08 * idx)


def run_stream(tasks: list[dict], stream: str, alpha: float, tau: float,
               seed: int = 20270104, decay_at_swap: bool = False) -> dict:
    """驱动真实 cascade LinUCB + 真实奖励表跑一遍流。

    decay_at_swap=True 时在流中点调用真实 cascade_decay（模拟 version_rebase
    事件钩子）——量化「漂移期衰减」对塌缩的拯救效果。此模式把 α 写入路由器
    持久状态、select 不再覆盖（对齐生产路径：decay 的 α 提升必须能生效）。
    """
    import random
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as td:
        rl.CASCADE_STATE_PATH = Path(td) / "cascade_router.json"
        rl._CASCADE = None
        if decay_at_swap:
            rl._cascade().alpha = alpha  # 生产语义：α 是状态，decay 事件提升它
        n = len(tasks)
        t_calls = t_correct = 0
        rewards: list[float] = []
        decayed = False
        for i, task in enumerate(tasks):
            if decay_at_swap and stream == "S2" and not decayed and i >= n // 2:
                rl.cascade_decay(reason="S2 swap (eval, version_rebase analog)")
                decayed = True
            sel = (rl.cascade_select(task) if decay_at_swap
                   else rl.cascade_select(task, alpha=alpha))
            arm = sel.get("arm", "student_first")
            p_ok = p_student(task, stream, i, n)
            if arm == "student_first":
                verified = rng.random() < p_ok
                _, reward = _reward_of(True, None, verified, tau)
                correct = verified
            else:
                t_calls += 1
                # 教师：学生本来会对 → 产出与学生一致（agr=True 多余调用）；
                # 否则修订成功（verified=True 有用调用）。模拟器语义与奖励表对齐。
                agr = rng.random() < p_ok
                _, reward = _reward_of(False, agr, True, tau)
                correct = True
            t_correct += int(correct)
            rewards.append(reward)
            rl.cascade_update(arm, reward, task)
        return {
            "alpha": alpha, "tau": tau,
            "teacher_call_rate": round(t_calls / n, 4),
            "agreement": round(t_correct / n, 4),
            "mean_reward": round(sum(rewards) / len(rewards), 4),
        }


def main() -> None:
    ap = argparse.ArgumentParser(description="级联路由流评测（Pareto）")
    ap.add_argument("--stream", choices=["S1", "S2", "S3", "ALL"], default="ALL")
    ap.add_argument("--n", type=int, default=400, help="每流长度")
    ap.add_argument("--alphas", type=float, nargs="+", default=[0.05, 0.1, 0.3, 0.6])
    ap.add_argument("--taus", type=float, nargs="+", default=[0.25, 0.5, 0.75])
    ap.add_argument("--decay-at-swap", action="store_true",
                    help="S2 流中点调用真实 cascade_decay（version_rebase 钩子模拟）")
    args = ap.parse_args()

    names = list(STREAMS) if args.stream == "ALL" else [args.stream]
    results: dict[str, list] = {}
    for name in names:
        tasks = STREAMS[name](args.n)
        rows = []
        # 基线：永远学生（期望 agreement = 流内 p_student 均值）/ 永远教师（理论锚点）
        exp_student = sum(p_student(t, name, i, args.n)
                          for i, t in enumerate(tasks)) / len(tasks)
        rows.append({"config": "always_student", "teacher_call_rate": 0.0,
                     "agreement": round(exp_student, 4)})
        rows.append({"config": "always_teacher", "teacher_call_rate": 1.0,
                     "agreement": 1.0})
        for alpha in args.alphas:
            for tau in args.taus:
                r = run_stream(tasks, name, alpha, tau)
                r["config"] = f"linucb a={alpha} tau={tau}"
                rows.append(r)
                if name == "S2" and args.decay_at_swap:
                    rd = run_stream(tasks, name, alpha, tau, decay_at_swap=True)
                    rd["config"] = f"linucb a={alpha} tau={tau} +decay@swap"
                    rows.append(rd)
        results[name] = rows
        print(f"\n== {name} (n={args.n}) ==")
        print(f"{'config':<24}{'call_rate':>10}{'agreement':>11}{'mean_rew':>10}")
        for r in rows:
            ag = "?" if r["agreement"] is None else f"{r['agreement']:.4f}"
            mr = r.get("mean_reward")
            print(f"{r['config']:<24}{r['teacher_call_rate']:>10.4f}{ag:>11}"
                  f"{mr if mr is not None else 0:>10.4f}")

    out_dir = REPO / "runtime" / "eval"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "cascade_pareto.json"
    out.write_text(json.dumps({"ts": time.time(), "n": args.n,
                               "p_in": P_IN, "p_out": P_OUT,
                               "results": results}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"\nsaved: {out}")


if __name__ == "__main__":
    main()
