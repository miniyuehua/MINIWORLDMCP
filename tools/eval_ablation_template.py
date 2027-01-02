# -*- coding: utf-8 -*-
"""EV-ABLATE：确定性模板骨架 vs 学生网络骨架 —— 全量 480 + NL 基准 10 的等价性与延迟消融。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from minworld_mcp import plans, plan_student as ps, nl_parse  # noqa: E402

DS = REPO / "runtime" / "training" / "plans_dataset.jsonl"
BENCH = REPO / "tools" / "nl_bench10.json"
OUT = REPO / "runtime" / "eval" / "ablation_template_vs_student.json"


def _measure(tasks: list[dict], rt, label: str) -> dict:
    eq = 0
    mism = []
    s_ms = []
    t_ms = []
    valid_fail = 0
    for t in tasks:
        t = json.loads(json.dumps(t))
        t0 = time.perf_counter()
        sk_s = rt.tokens_to_skeleton(rt.greedy_decode(t))
        s_ms.append((time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        sk_t = ps.template_skeleton(t)
        t_ms.append((time.perf_counter() - t0) * 1000)
        if sk_s == sk_t:
            eq += 1
        else:
            mism.append({"task": t, "skel_student": sk_s[:6], "skel_template": sk_t[:6]})
        try:
            plan_t = ps.compose_plan(t, sk_t)
            plans.validate_ops(plan_t)
            plans.dry_run(plan_t)
        except Exception as e:  # noqa: BLE001
            valid_fail += 1
            mism.append({"task": t, "validate_error": str(e)})
    return {
        "label": label,
        "n": len(tasks),
        "skeleton_identical": eq,
        "skeleton_mismatch": len(tasks) - eq,
        "template_plan_valid": len(tasks) - valid_fail,
        "student_decode_mean_ms": round(sum(s_ms) / len(s_ms), 3),
        "student_decode_max_ms": round(max(s_ms), 3),
        "template_mean_ms": round(sum(t_ms) / len(t_ms), 4),
        "template_max_ms": round(max(t_ms), 4),
        "mismatch_samples": mism[:3],
    }


def main() -> None:
    ds = [json.loads(l) for l in DS.read_text(encoding="utf-8").splitlines() if l.strip()]
    tasks_ds = [s["task"] for s in ds]
    bench = json.loads(BENCH.read_text(encoding="utf-8"))
    tasks_bench = [it["expected"] for it in bench["items"]]

    rt = ps.get_runtime()
    rt.greedy_decode(tasks_ds[0])  # 预热
    out = {"dataset480": _measure(tasks_ds, rt, "plans_dataset_480"),
           "nl_bench10": _measure(tasks_bench, rt, "nl_bench10")}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in out.items():
        print(k, "n=", v["n"], "skel_identical=", v["skeleton_identical"],
              "mismatch=", v["skeleton_mismatch"], "valid=", v["template_plan_valid"],
              "student_ms=", v["student_decode_mean_ms"], "tpl_ms=", v["template_mean_ms"])
        if v["mismatch_samples"]:
            print("  mismatch sample:", json.dumps(v["mismatch_samples"][0], ensure_ascii=False)[:400])


if __name__ == "__main__":
    main()
