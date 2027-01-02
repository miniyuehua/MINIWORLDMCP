# -*- coding: utf-8 -*-
"""EV-NL-BENCH：10 条自然语言指令基准（parse 基线 + propose 端到端）。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from minworld_mcp import plans, plan_student, nl_parse  # noqa: E402

BENCH = REPO / "tools" / "nl_bench10.json"
OUT = REPO / "runtime" / "eval" / "nl_bench10_report.json"


def main() -> None:
    spec = json.loads(BENCH.read_text(encoding="utf-8"))
    rows = []
    for it in spec["items"]:
        row = {"id": it["id"], "text": it["text"]}
        t0 = time.perf_counter()
        try:
            got = nl_parse.parse_request(it["text"])
            row["parse_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            row["parse_ok"] = True
            row["expect_exact"] = (got == it["expected"])
            row["got"] = got if not row["expect_exact"] else None
        except Exception as e:  # noqa: BLE001
            row["parse_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            row["parse_ok"] = False
            row["expect_exact"] = False
            row["error"] = str(e)
            rows.append(row)
            continue
        t1 = time.perf_counter()
        try:
            res = plan_student.propose(json.loads(json.dumps(got)))
            plan = res.get("plan") or []
            plans.validate_ops(plan)
            dry = plans.dry_run(plan)
            row["propose_ms"] = round((time.perf_counter() - t1) * 1000, 3)
            row["propose_ok"] = bool(plan) and dry.get("ok") is True
            row["via"] = res.get("via")
            row["n_ops"] = len(plan)
        except Exception as e:  # noqa: BLE001
            row["propose_ms"] = round((time.perf_counter() - t1) * 1000, 3)
            row["propose_ok"] = False
            row["error"] = str(e)
        rows.append(row)

    n = len(rows)
    summary = {
        "n": n,
        "parse_ok": sum(r["parse_ok"] for r in rows),
        "expect_exact": sum(r["expect_exact"] for r in rows),
        "propose_ok": sum(r.get("propose_ok", False) for r in rows),
        "mean_parse_ms": round(sum(r["parse_ms"] for r in rows) / n, 3),
        "mean_propose_ms": round(sum(r.get("propose_ms", 0.0) for r in rows) / n, 3),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print("summary:", json.dumps(summary, ensure_ascii=False))
    for r in rows:
        if not r["expect_exact"] or not r.get("propose_ok", False):
            print(" !!", r["id"], r["text"], "->", json.dumps(r.get("got") or r.get("error"), ensure_ascii=False)[:200])


if __name__ == "__main__":
    main()
