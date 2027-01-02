# -*- coding: utf-8 -*-
"""评分：U-TAB2-01 shell_box 教师 A/B 补样（条件 A vs B，agree vs perturb）。"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

from score_teacher_ab import _parse_output  # noqa: E402
from score_teacher_ab_full import _mismatch_class, _score_task  # noqa: E402

OUT = REPO / "runtime" / "eval" / "teacher_ab_shellbox"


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
    (OUT / "report.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{'条件/flavor':<12}{'n':>4}{'决策正确':>9}{'精确agr':>9}{'结构一致':>9}{'合法':>7}")
    for k, v in summary.items():
        print(f"{k:<12}{v['n']:>4}{v['decision_ok']:>9.0%}{v['exact_agr']:>9.0%}"
              f"{v['struct_match']:>9.0%}{v['valid_plan']:>7.0%}  {v['mismatch_kinds']}")
    for r in rows:
        if r["mismatch"]:
            print("  mismatch:", r["id"], r["cond"], r["flavor"], r["decision"], r["mismatch"])


if __name__ == "__main__":
    main()
