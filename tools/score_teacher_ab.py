# -*- coding: utf-8 -*-
"""教师 A/B 评分器：读 outputs/*.json vs manifest.json 金标，产出对比报告。

指标（逐任务）：
- exact: 教师最终 plan 的 plan_id == 金标 plan_id（agr，与生产反馈同义）
- struct: op 序列（op 名+数量+blockid 多重集）与金标一致（宽松结构分）
- decision_ok: agree 任务 accept=正确；perturb 任务 revise=正确
汇总：按条件 × flavor 聚合。
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "runtime" / "eval" / "teacher_ab"
sys.path.insert(0, str(REPO))

from minworld_mcp import plans  # noqa: E402


def _struct_sig(plan: list) -> tuple:
    return tuple(sorted(
        (op["op"], json.dumps(op.get("blockid")),
         json.dumps(op.get("dims")), json.dumps(op.get("origin")))
        for op in plan if op.get("op") == "block_fill"))


def _parse_output(path: Path) -> dict[int, dict]:
    raw = path.read_text(encoding="utf-8")
    m = re.search(r"\{.*\}", raw, re.S)
    data = json.loads(m.group(0))
    return {r["id"]: r for r in data["results"]}


def main() -> None:
    manifest = json.loads((OUT / "manifest.json").read_text(encoding="utf-8"))
    gold_by_id = {it["id"]: it for it in manifest["items"]}

    rows: list[dict] = []
    for cond in ("A", "B"):
        teacher_plan_ids: dict[str, int] = {}
        per_task: dict[int, dict] = {}
        for b in range(1, 5):
            f = OUT / "outputs" / f"{cond}{b}.json"
            if not f.exists():
                print(f"!! 缺失 {f.name}")
                continue
            try:
                res = _parse_output(f)
            except Exception as e:
                print(f"!! 解析失败 {f.name}: {e}")
                continue
            for tid, r in res.items():
                it = gold_by_id.get(tid)
                if it is None:
                    continue
                plan = r.get("plan") or []
                try:
                    plans.validate_ops(plan)
                    pid = plans.plan_id(plan)
                    valid = True
                except Exception:
                    pid, valid = None, False
                exact = valid and pid == it["gold_plan_id"]
                struct = valid and _struct_sig(plan) == _struct_sig(it["gold"])
                ideal_dec = "accept" if it["flavor"] == "agree" else "revise"
                per_task[tid] = {
                    "cond": cond, "id": tid, "flavor": it["flavor"],
                    "task_type": it["task"]["task"],
                    "decision": r.get("decision"), "decision_ok": r.get("decision") == ideal_dec,
                    "valid": valid, "exact": exact, "struct": struct,
                    "n_ops_teacher": len(plan), "n_ops_gold": len(it["gold"]),
                }
                if exact:
                    teacher_plan_ids[pid] = teacher_plan_ids.get(pid, 0) + 1
        rows += list(per_task.values())

    # 汇总
    summary: dict[str, dict] = {}
    for cond in ("A", "B"):
        for flavor in ("agree", "perturb"):
            sub = [r for r in rows if r["cond"] == cond and r["flavor"] == flavor]
            if not sub:
                continue
            summary[f"{cond}/{flavor}"] = {
                "n": len(sub),
                "decision_ok": sum(r["decision_ok"] for r in sub) / len(sub),
                "exact_agr": sum(r["exact"] for r in sub) / len(sub),
                "struct_match": sum(r["struct"] for r in sub) / len(sub),
                "valid_json_plan": sum(r["valid"] for r in sub) / len(sub),
            }
    for cond in ("A", "B"):
        sub = [r for r in rows if r["cond"] == cond]
        if sub:
            summary[f"{cond}/ALL"] = {
                "n": len(sub),
                "decision_ok": sum(r["decision_ok"] for r in sub) / len(sub),
                "exact_agr": sum(r["exact"] for r in sub) / len(sub),
                "struct_match": sum(r["struct"] for r in sub) / len(sub),
            }

    report = {"summary": summary, "rows": rows}
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
    print(f"{'条件':<4}{'flavor':<9}{'n':>3}{'决策正确':>10}{'精确agr':>10}{'结构一致':>10}{'合法JSON':>10}")
    for k, v in summary.items():
        if "/" not in k or "ALL" in k:
            continue
        print(f"{k.split('/')[0]:<4}{k.split('/')[1]:<9}{v['n']:>3}"
              f"{v['decision_ok']:>10.0%}{v['exact_agr']:>10.0%}"
              f"{v['struct_match']:>10.0%}{v['valid_json_plan']:>10.0%}")
    print()
    for k, v in summary.items():
        if "ALL" in k:
            print(f"{k}: n={v['n']} 决策正确={v['decision_ok']:.0%} "
                  f"精确agr={v['exact_agr']:.0%} 结构一致={v['struct_match']:.0%}")
    # 逐任务明细（失配行）
    print("\n失配明细:")
    for r in rows:
        if not r["exact"]:
            print(f"  [{r['cond']}{r['id']}] {r['flavor']:<7} {r['task_type']:<14} "
                  f"dec={r['decision']} ok={r['decision_ok']} valid={r['valid']} "
                  f"struct={r['struct']} ops {r['n_ops_teacher']}vs{r['n_ops_gold']}")


if __name__ == "__main__":
    main()
