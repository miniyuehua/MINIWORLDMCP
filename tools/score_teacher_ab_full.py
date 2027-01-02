# -*- coding: utf-8 -*-
"""教师 A/B 扩样评分器（EV-TAB-2）：88 任务主实验 + 重复采样方差估计。

输出：
- runtime/eval/teacher_ab_full/report.json：summary（条件×flavor）、rows、失配归类
- runtime/eval/teacher_ab_full/variance.json：轮1(EV-TAB-1) vs 轮2(repeat2) 重复一致率
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

from minworld_mcp import plans  # noqa: E402
from score_teacher_ab import _parse_output, _struct_sig  # noqa: E402

OUT = REPO / "runtime" / "eval" / "teacher_ab_full"
R1 = REPO / "runtime" / "eval" / "teacher_ab"
R2 = REPO / "runtime" / "eval" / "teacher_ab_repeat2"


def _score_task(it: dict, r: dict) -> dict:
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
    return {
        "id": it["id"], "flavor": it["flavor"], "task_type": it["task"]["task"],
        "decision": r.get("decision"), "decision_ok": r.get("decision") == ideal_dec,
        "valid": valid, "exact": exact, "struct": struct,
        "plan_id": pid, "n_ops_teacher": len(plan), "n_ops_gold": len(it["gold"]),
    }


def _mismatch_class(row: dict) -> str:
    """失配归类：struct=True 但 exact=False → 验证/风格语义差异；否则几何差异。"""
    if row["exact"]:
        return ""
    if not row["valid"]:
        return "invalid_plan"
    return "style_or_verify" if row["struct"] else "geometry"


def main() -> None:
    manifest = json.loads((OUT / "manifest.json").read_text(encoding="utf-8"))
    gold = {it["id"]: it for it in manifest["items"]}

    rows: list[dict] = []
    for cond in ("A", "B"):
        for f in sorted((OUT / "outputs").glob(f"{cond}*.json")):
            try:
                res = _parse_output(f)
            except Exception as e:
                print(f"!! 解析失败 {f.name}: {e}")
                continue
            for tid, r in res.items():
                it = gold.get(tid)
                if it is None:
                    continue
                row = _score_task(it, r)
                row["cond"] = cond
                row["mismatch"] = _mismatch_class(row)
                rows.append(row)

    summary: dict[str, dict] = {}
    for cond in ("A", "B"):
        for flavor in ("agree", "perturb", None):
            sub = [r for r in rows if r["cond"] == cond and (flavor is None or r["flavor"] == flavor)]
            if not sub:
                continue
            key = f"{cond}/{flavor or 'ALL'}"
            summary[key] = {
                "n": len(sub),
                "decision_ok": round(sum(r["decision_ok"] for r in sub) / len(sub), 4),
                "exact_agr": round(sum(r["exact"] for r in sub) / len(sub), 4),
                "struct_match": round(sum(r["struct"] for r in sub) / len(sub), 4),
                "valid_plan": round(sum(r["valid"] for r in sub) / len(sub), 4),
                "mismatch_kinds": dict(Counter(r["mismatch"] for r in sub if r["mismatch"])),
            }
    # 按任务类型
    by_type: dict[str, dict] = {}
    for cond in ("A", "B"):
        for tt in sorted({r["task_type"] for r in rows}):
            sub = [r for r in rows if r["cond"] == cond and r["task_type"] == tt]
            if sub:
                by_type[f"{cond}/{tt}"] = {
                    "n": len(sub),
                    "exact_agr": round(sum(r["exact"] for r in sub) / len(sub), 4),
                    "decision_ok": round(sum(r["decision_ok"] for r in sub) / len(sub), 4),
                }

    (OUT / "report.json").write_text(
        json.dumps({"summary": summary, "by_type": by_type, "rows": rows},
                   ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"{'条件/flavor':<12}{'n':>4}{'决策正确':>9}{'精确agr':>9}{'结构一致':>9}{'合法':>7}")
    for k, v in summary.items():
        print(f"{k:<12}{v['n']:>4}{v['decision_ok']:>9.0%}{v['exact_agr']:>9.0%}"
              f"{v['struct_match']:>9.0%}{v['valid_plan']:>7.0%}  {v['mismatch_kinds']}")

    # ---------- 重复采样方差（轮1 vs 轮2，同 16 任务同条件） ----------
    m1 = json.loads((R1 / "manifest.json").read_text(encoding="utf-8"))
    g1 = {it["id"]: it for it in m1["items"]}
    r1: dict[tuple[str, int], dict] = {}
    r2: dict[tuple[str, int], dict] = {}
    for cond in ("A", "B"):
        for b in range(1, 5):
            for d, dst in ((R1, r1), (R2, r2)):
                f = d / "outputs" / f"{cond}{b}.json"
                if not f.exists():
                    continue
                try:
                    for tid, rr in _parse_output(f).items():
                        if tid in g1:
                            row = _score_task(g1[tid], rr)
                            dst[(cond, tid)] = row
                except Exception as e:
                    print(f"!! 方差解析失败 {d.name}/{f.name}: {e}")
    var: dict[str, dict] = {}
    for cond in ("A", "B"):
        keys = sorted(k for k in r1 if k[0] == cond and k in r2)
        if not keys:
            continue
        n = len(keys)
        exact_same = sum(1 for k in keys if r1[k]["exact"] == r2[k]["exact"]) / n
        dec_same = sum(1 for k in keys if r1[k]["decision"] == r2[k]["decision"]) / n
        both_exact = sum(1 for k in keys if r1[k]["exact"] and r2[k]["exact"]) / n
        var[f"{cond}"] = {
            "n": n,
            "exact_outcome_agreement": round(exact_same, 4),
            "decision_agreement": round(dec_same, 4),
            "both_exact_rate": round(both_exact, 4),
            "r1_exact_rate": round(sum(r1[k]["exact"] for k in keys) / n, 4),
            "r2_exact_rate": round(sum(r2[k]["exact"] for k in keys) / n, 4),
            "flips": [
                {"id": k[1], "task_type": r1[k]["task_type"], "flavor": r1[k]["flavor"],
                 "r1_exact": r1[k]["exact"], "r2_exact": r2[k]["exact"],
                 "r1_dec": r1[k]["decision"], "r2_dec": r2[k]["decision"]}
                for k in keys if (r1[k]["exact"] != r2[k]["exact"])
                or (r1[k]["decision"] != r2[k]["decision"])
            ],
        }
    (OUT / "variance.json").write_text(json.dumps(var, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n重复采样方差（轮1 vs 轮2）:")
    for cond, v in var.items():
        print(f"  {cond}: n={v['n']} exact一致={v['exact_outcome_agreement']:.0%} "
              f"决策一致={v['decision_agreement']:.0%} "
              f"r1={v['r1_exact_rate']:.0%} r2={v['r2_exact_rate']:.0%} "
              f"flips={len(v['flips'])}")
        for fl in v["flips"]:
            print(f"    flip [{cond}{fl['id']}] {fl['task_type']:<12}{fl['flavor']:<8} "
                  f"exact {fl['r1_exact']}→{fl['r2_exact']} dec {fl['r1_dec']}→{fl['r2_dec']}")


if __name__ == "__main__":
    main()
