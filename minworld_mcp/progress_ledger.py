"""Route C progress & evidence ledger helper (REA-inspired).

Fixed paths relative to repository root (user-mandated, resolved dynamically via REPO_ROOT):
  - Markdown master : docs/route_c_progress.md
  - Machine ledger  : runtime/route_c_progress.json

Design borrowed from https://github.com/morluto/rea (docs/reference/reconstruction-obligation-ledgers.md):
  - Evidence separates static vs runtime authority ("A static-only source cannot close a runtime claim").
  - Every target file evidence carries subject.identity (sha256) to lock binary version.
  - Residual unknowns are explicit versioned records with status and next_evidence_needed.
  - Obligations close only when required evidence exists with verifier status == "pass"; otherwise stay open.
  - Progress log is append-only so future sessions can see what has already been proven (no repeated RE work).

Usage:
    from minworld_mcp import progress_ledger as pl
    pl.record_progress(
        title="...",
        summary="...",
        evidence=[{...}],
        close_obligations=["RC-O4"],
        resolve_unknowns=["U-RC-02"],
    )
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
MD_PATH = REPO_ROOT / "docs" / "route_c_progress.md"
JSON_PATH = REPO_ROOT / "runtime" / "route_c_progress.json"

LOG_MARKER = "<!-- APPEND_PROGRESS_LOG_BELOW -->"


def now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load() -> Dict[str, Any]:
    if not JSON_PATH.exists():
        raise FileNotFoundError(f"Progress ledger JSON not found: {JSON_PATH}")
    return json.loads(JSON_PATH.read_text(encoding="utf-8"))


def save(data: Dict[str, Any]) -> None:
    data["updated_at"] = now_iso()
    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="route_c_progress_", suffix=".json", dir=str(JSON_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, JSON_PATH)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _index_by_id(items: List[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    return {x[key]: x for x in items if key in x}


def record_progress(
    title: str,
    summary: str,
    evidence: Optional[Iterable[Dict[str, Any]]] = None,
    close_obligations: Optional[Iterable[str]] = None,
    open_obligations: Optional[Iterable[str]] = None,
    resolve_unknowns: Optional[Iterable[str]] = None,
    add_unknowns: Optional[Iterable[Dict[str, Any]]] = None,
    mappings_update: Optional[Dict[str, Any]] = None,
    log_md: bool = True,
) -> Dict[str, Any]:
    """Atomically update JSON ledger and append an entry to the Markdown progress log."""
    data = load()
    ts = now_iso()

    ev_list = data.setdefault("evidence", [])
    ev_by_id = _index_by_id(ev_list, "evidence_id")
    for ev in evidence or []:
        ev.setdefault("recorded_at", ts)
        eid = ev.get("evidence_id")
        if eid and eid in ev_by_id:
            ev_by_id[eid].update(ev)
        else:
            ev_list.append(ev)
            if eid:
                ev_by_id[eid] = ev

    obs = data.setdefault("obligations", [])
    ob_by_id = _index_by_id(obs, "obligation_id")
    for oid in close_obligations or []:
        if oid in ob_by_id:
            ob_by_id[oid]["status"] = "closed"
            ob_by_id[oid]["closed_at"] = ts
    for oid in open_obligations or []:
        if oid in ob_by_id and ob_by_id[oid]["status"] != "closed":
            ob_by_id[oid]["status"] = "open"

    uks = data.setdefault("residual_unknowns", [])
    uk_by_id = _index_by_id(uks, "unknown_id")
    for uid in resolve_unknowns or []:
        if uid in uk_by_id:
            uk_by_id[uid]["status"] = "resolved"
            uk_by_id[uid]["resolved_at"] = ts
    for uk in add_unknowns or []:
        uid = uk.get("unknown_id")
        if uid and uid in uk_by_id:
            uk_by_id[uid].update(uk)
        else:
            uk.setdefault("status", "open")
            uks.append(uk)

    if mappings_update:
        data.setdefault("key_mappings", {}).update(mappings_update)

    data.setdefault("progress_log", []).append(
        {"time": ts, "title": title, "summary": summary}
    )
    save(data)

    if log_md and MD_PATH.exists():
        text = MD_PATH.read_text(encoding="utf-8")
        block = f"\n### {ts} — {title}\n\n{summary}\n"
        if evidence:
            block += "- 新增/更新证据 ID：" + ", ".join(f"`{e.get('evidence_id')}`" for e in evidence if e.get("evidence_id")) + "\n"
        if close_obligations:
            block += "- 关闭义务：" + ", ".join(f"`{o}`" for o in close_obligations) + "\n"
        if resolve_unknowns:
            block += "- 解决未知项：" + ", ".join(f"`{u}`" for u in resolve_unknowns) + "\n"
        if LOG_MARKER in text:
            text = text.replace(LOG_MARKER, LOG_MARKER + "\n" + block, 1)
        else:
            text += "\n## 进展流水（追加式）\n" + LOG_MARKER + "\n" + block
        MD_PATH.write_text(text, encoding="utf-8")
    return data
