"""drift_sentinel — batch health check over every routable recipe in the master table.

Run after game version updates and at session start: iterates master_index entries with
recipe_path, executes each recipe's L0 version probe, and marks failures as `drifted`
(router then permanently skips them until re-verified). Output: health report (stdout + JSON).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asset_router as ar  # noqa: E402


def check_all(force: bool = False) -> dict[str, Any]:
    idx = ar.load_index()
    report: dict[str, Any] = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                              "recipes": [], "entries_summary": {}}
    status_counts: dict[str, int] = {}
    for eid, e in idx["entries"].items():
        status_counts[e.get("status", "?")] = status_counts.get(e.get("status", "?"), 0) + 1
        rp = e.get("recipe_path")
        if not rp:
            continue
        row: dict[str, Any] = {"entry_id": eid, "recipe_path": rp, "tags": e.get("intent_tags")}
        try:
            mod = ar._load_recipe(rp)
            res = ar.probe(mod, eid, level="L0", force=force)
            row["probe_ok"] = bool(res.get("ok"))
            row["probe_status"] = res.get("status")
            if res.get("ok"):
                if e.get("status") in ("drifted", "re_verify_pending"):
                    # probe passes again -> auto re-verify (self-healing writeback)
                    idx["entries"][eid]["status"] = "verified"
                    idx["entries"][eid]["re_verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
                    ar.save_index(idx)
                    row["action"] = "re-verified (probe recovered)"
            elif res.get("status") == "version_drift" and e.get("status") == "verified":
                # only genuine version drift marks the entry; load errors are reported, not marked
                ar._mark_drifted(eid)
                row["action"] = "marked drifted in master table"
        except FileNotFoundError as ex:
            row["probe_ok"] = False
            row["probe_status"] = "recipe_missing"
            row["error"] = str(ex)[:200]
            row["action"] = "reported only (missing recipe file is not version drift)"
        except Exception as ex:  # noqa: BLE001
            row["probe_ok"] = False
            row["probe_status"] = "load_error"
            row["error"] = f"{type(ex).__name__}: {ex}"[:200]
            row["action"] = "reported only (load error is not version drift)"
        report["recipes"].append(row)
    report["entries_summary"] = status_counts
    report["verdict"] = ("all_green" if all(r.get("probe_ok") for r in report["recipes"]) and report["recipes"]
                         else "drift_detected")
    return report


def main() -> int:
    rep = check_all(force=True)
    out = Path(__file__).resolve().parent.parent / "runtime" / "assets" / "drift_report.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0 if rep["verdict"] == "all_green" else 1


if __name__ == "__main__":
    raise SystemExit(main())
