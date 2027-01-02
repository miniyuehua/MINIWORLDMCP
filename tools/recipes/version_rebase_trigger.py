"""Recipe: version_rebase_trigger — post-update anchor recalculation with verdict-driven escalation.

Runs tools/version_rebase.py rebase with the SYSTEM python (capstone required; repo .venv
lacks it), reads runtime/version_rebase_report.json, and maps verdict -> escalate level:
  no_module_change                          -> completed (no action)
  auto_rebase_ready_review_and_smoke_test   -> partial (AI reviews then --apply/--update-manifest)
  manual_attention_required                 -> capability_gap (string-xref re-anchoring per playbook)

Boundary: read-only recalculation by default (--apply is a separate AI-reviewed step).
Does NOT fix drift itself; it diagnoses and routes.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

RECIPE: dict[str, Any] = {
    "id": "version_rebase_trigger",
    "intent_tags": ["version_rebase", "drift_diagnose", "post_update_check"],
    "intent": "After a game update, recalculate all anchors/bindings against the live modules and classify the result (no change / auto-ready / manual).",
    "intent_zh": "游戏更新后一键重算锚点并分级：无变化 / 可自动重提 / 需手工重锚（playbook 字符串 xref）",
    "capability_boundary": (
        "Diagnose only by default (no --apply). Uses SYSTEM python for capstone - if the recipe "
        "interpreter lacks capstone it locates an eligible interpreter, else escalates. "
        "Applying rebased bindings is a separate confirm-gated AI-reviewed action."
    ),
    "preconditions": {},
    "postconditions": {"report_verdict_classified": True},
    "version_probe": "probe_v0",
    "verified": ["docs/version_rebase_playbook.md", "runtime/version_rebase_report.json"],
    "confirm_required": False,
}

_VERDICT_MAP = {
    "no_module_change": ("completed", None),
    "auto_rebase_ready_review_and_smoke_test":
        ("partial", {"level": "review_required",
                     "reason": "rebase produced auto-applicable bindings - review report then rerun with apply=True",
                     "suggested_next": "rerun recipe with {'apply': True} after reviewing the report"}),
    "manual_attention_required":
        ("capability_gap", {"level": "capability_gap",
                            "reason": "signature drift or ambiguous candidates - manual string-xref re-anchoring required",
                            "context_pack": ["docs/version_rebase_playbook.md §4", "runtime/version_rebase_report.json"]}),
}


_last_rc = 1


def _has_capstone(exe: str) -> bool:
    global _last_rc
    try:
        p = subprocess.run([exe, "-c", "import capstone"], capture_output=True, timeout=30)
        _last_rc = p.returncode
        return p.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _find_python_with_capstone() -> str | None:
    candidates = [sys.executable, "python", "python3", "py"]
    seen = set()
    for exe in candidates:
        if not exe or exe in seen:
            continue
        seen.add(exe)
        try:
            if _has_capstone(exe):
                return exe
        except Exception:  # noqa: BLE001
            continue
    return None


def probe_v0(params: dict[str, Any] | None = None) -> dict[str, Any]:
    exe = _find_python_with_capstone()
    if not exe:
        return {"ok": False, "status": "interpreter_unavailable",
                "reason": "no interpreter with capstone found (system python required)"}
    return {"ok": True, "status": "verified", "detail": {"python": exe}}


def run(params: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    exe = params.get("python") or _find_python_with_capstone()
    if not exe:
        return {"status": "precondition_failed", "recipe_id": RECIPE["id"],
                "escalate": {"level": "precondition_failed",
                             "reason": "no capstone-capable interpreter; install capstone or pass params.python"},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    root = Path(__file__).resolve().parents[2]  # tools/recipes/<file>.py -> repo root
    script = root / "tools" / "version_rebase.py"
    cmd = [exe, str(script), "rebase"]
    if params.get("apply"):
        cmd.append("--apply")
    if params.get("update_manifest"):
        cmd.append("--update-manifest")
    if params.get("game_dir"):
        cmd += ["--game-dir", str(params["game_dir"])]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=float(params.get("timeout_s", 600)),
                           cwd=str(root))
    except subprocess.TimeoutExpired:
        return {"status": "partial", "recipe_id": RECIPE["id"],
                "escalate": {"level": "failed", "reason": "rebase timed out"},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    report_path = root / "runtime" / "version_rebase_report.json"
    if not report_path.exists():
        return {"status": "partial", "recipe_id": RECIPE["id"],
                "escalate": {"level": "failed", "reason": "no report produced",
                             "context_pack": {"stdout": p.stdout[-500:], "stderr": p.stderr[-300:]}},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}
    report = json.loads(report_path.read_text(encoding="utf-8"))
    verdict = str(report.get("verdict", ""))
    status, esc = _VERDICT_MAP.get(verdict, ("partial", {"level": "review_required",
                                                         "reason": f"unknown verdict {verdict}"}))
    if params.get("apply") and verdict == "auto_rebase_ready_review_and_smoke_test":
        esc = {"level": "review_required", "reason": "applied - smoke test now (brief + one recipe probe)"}
        status = "partial"
    out = {
        "status": status,
        "recipe_id": RECIPE["id"],
        "steps": [{"step": "rebase", "ok": verdict == "no_module_change",
                   "detail": {"verdict": verdict, "cmd": cmd[1:] if len(cmd) > 6 else cmd}}],
        "verify": {"postconditions": RECIPE["postconditions"], "verdict": verdict},
        "outputs": {"verdict": verdict, "report": report_path.as_posix(), "python": exe,
                    "rebuild_mw_bridge_recommended": report.get("rebuild_mw_bridge_recommended")},
        "escalate": esc,
        "elapsed_ms": round((time.monotonic() - t0) * 1000),
    }
    return out
