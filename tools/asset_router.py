"""asset_router — programmatic intent routing over the master asset table.

Design (agreed 2027-01-02, three-layer routing):
  L1 fast path  : intent tags -> recipe -> version probe -> precondition check (brief) -> run -> postcondition assert
  L2 LLM hop    : capability_gap / new intent / drift -> escalate dict with context_pack (AI decides, zero re-lookup)
  L3 writeback  : AI-verified new chains get registered here (register()) and drop to L1 next time

This module NEVER hides failures: every non-completed return carries an `escalate`
payload with level + reason + context_pack so the calling agent can triage instantly.

MCP exposure: minworld_mcp.server.mw_route_exec (T1 execution channel; T0 brief unchanged).
"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MASTER_INDEX = ROOT / "runtime" / "assets" / "master_index.json"
INTENT_LOG = ROOT / "runtime" / "assets" / "intent_log.jsonl"

# probe result cache: (recipe_id, level) -> (expires_at, result)
_PROBE_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
PROBE_TTL_S = 60.0


# --------------------------------------------------------------------------- master table

def load_index() -> dict[str, Any]:
    return json.loads(MASTER_INDEX.read_text(encoding="utf-8"))


def save_index(data: dict[str, Any]) -> None:
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    MASTER_INDEX.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# --------------------------------------------------------------------------- recipe loading

def _load_recipe(recipe_path: str) -> Any:
    """Import a recipe module by file path. Relative paths resolve against, in order:
    master_index dir (runtime/assets), repo root, CWD."""
    p = Path(recipe_path)
    if not p.is_absolute():
        for base in (MASTER_INDEX.parent, ROOT, Path.cwd()):
            cand = base / recipe_path
            if cand.exists():
                p = cand
                break
    spec = importlib.util.spec_from_file_location(f"recipe_{p.stem}", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def resolve(intent_tags: list[str] | str) -> dict[str, Any]:
    """Resolve intent tags -> best recipe entry. Returns {hit, entry_id, entry, recipe_mod?}.

    Resolution order: exact recipe_path with matching tag > entry with matching tag.
    Unresolved intents are logged for L3 intent acquisition (2nd occurrence escalates with hint).
    """
    tags = [t.strip() for t in (intent_tags.split(",") if isinstance(intent_tags, str) else intent_tags) if t.strip()]
    idx = load_index()
    best: tuple[str, dict[str, Any]] | None = None
    for eid, e in idx["entries"].items():
        if e.get("status") not in ("verified",):
            continue  # drifted/dead_end entries are never routed
        overlap = set(tags) & set(e.get("intent_tags") or [])
        if overlap and e.get("recipe_path") and (best is None or len(overlap) > len(set(tags) & set(best[1].get("intent_tags") or []))):
            best = (eid, e)
    if best:
        mod = _load_recipe(best[1]["recipe_path"])
        return {"hit": True, "entry_id": best[0], "entry": best[1], "recipe_mod": mod,
                "matched_tags": sorted(set(tags) & set(best[1].get("intent_tags") or []))}
    _log_unresolved(tags)
    return {"hit": False, "escalate": _new_intent_escalation(tags, idx)}


def _log_unresolved(tags: list[str]) -> None:
    try:
        INTENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with INTENT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "tags": tags}) + "\n")
    except OSError:
        pass


def _occurrences(tags: list[str]) -> int:
    if not INTENT_LOG.exists():
        return 0
    n = 0
    for line in INTENT_LOG.read_text(encoding="utf-8").splitlines():
        try:
            if set(tags) <= set(json.loads(line).get("tags") or []):
                n += 1
        except json.JSONDecodeError:
            continue
    return n


def _new_intent_escalation(tags: list[str], idx: dict[str, Any]) -> dict[str, Any]:
    occ = _occurrences(tags)
    # candidate entries sharing any tag (partial matches useful for LLM triage)
    partial = [{"entry_id": k, "tags": e.get("intent_tags"), "status": e.get("status")}
               for k, e in idx["entries"].items()
               if set(tags) & set(e.get("intent_tags") or [])]
    return {
        "level": "capability_gap",
        "reason": f"no verified recipe for intent tags {tags}",
        "intent_log_occurrences": occ,
        "recipe_candidate_hint": (
            f"same intent seen {occ} times - consider solidifying into a recipe (L3 writeback)" if occ >= 2
            else ("partial matches in master table exist - review boundary fields" if partial else None)),
        "context_pack": {"partial_entries": partial, "tags": tags},
    }


# --------------------------------------------------------------------------- probes

def probe(recipe_mod: Any, recipe_id: str, level: str = "L0", force: bool = False) -> dict[str, Any]:
    """Run the recipe's version probe with TTL cache. level: L0 cheap (default) / L1 brief-state."""
    key = (recipe_id, level)
    if not force:
        cached = _PROBE_CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            return {**cached[1], "cached": True}
    fn = getattr(recipe_mod, "probe_v0", None)
    if fn is None:
        result = {"ok": True, "status": "no_probe", "detail": "recipe has no probe_v0 (allowed for pure-logic recipes)"}
    else:
        result = fn({})
    if result.get("ok"):
        _PROBE_CACHE[key] = (time.monotonic() + PROBE_TTL_S, result)
    return result


# --------------------------------------------------------------------------- preconditions

def check_preconditions(recipe_mod: Any, brief_state: dict[str, Any] | None) -> dict[str, Any]:
    """Assert recipe preconditions against brief.map_state (T0 first-channel). Program, not language."""
    rec = getattr(recipe_mod, "RECIPE", None)
    required = rec.get("preconditions", {}) if isinstance(rec, dict) else {}
    if not required:
        return {"ok": True, "checked": []}
    ms = (brief_state or {}).get("map_state") or {}
    problems = []
    for key, want in required.items():
        got = ms.get(key)
        if key == "bridge_online":
            ok = bool(got)
        else:
            ok = (got == want)
        if not ok:
            problems.append({"field": f"map_state.{key}", "want": want, "got": got})
    return {"ok": not problems, "problems": problems, "checked": list(required.keys())}


# --------------------------------------------------------------------------- execution

def run(intent: str, params: dict[str, Any] | None = None, confirm: bool = False,
        brief_state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Main entry. Contract result: {status, route, steps/verify (from recipe), escalate, elapsed_ms}.

    status: completed | precondition_failed | capability_gap | version_drift | partial | failed
    confirm is required for recipes declaring confirm_required (real-world mutation gate,
    consistent with existing MCP confirm discipline).
    """
    t0 = time.monotonic()
    params = dict(params or {})
    r = resolve(intent)
    if not r.get("hit"):
        return {"status": "capability_gap", "route": {"intent": intent, "resolved": False},
                "escalate": r["escalate"],
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}

    entry, mod = r["entry"], r["recipe_mod"]
    rec = mod.RECIPE if isinstance(getattr(mod, "RECIPE", None), dict) else {}
    if rec.get("confirm_required") and not confirm:
        return {"status": "precondition_failed",
                "route": {"recipe_id": rec.get("id"), "entry_id": r["entry_id"]},
                "escalate": {"level": "confirm_required",
                             "reason": f"recipe {rec.get('id')} mutates real world state; re-call with confirm=True",
                             "context_pack": {"intent_zh": rec.get("intent_zh")}},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}

    # L0 probe (drift gate)
    p = probe(mod, rec.get("id") or r["entry_id"])
    if not p.get("ok"):
        _mark_drifted(r["entry_id"])
        return {"status": "version_drift", "route": {"recipe_id": rec.get("id"), "entry_id": r["entry_id"]},
                "escalate": {"level": "version_drift",
                             "reason": "version probe failed - recipe marked drifted in master table",
                             "probe": p,
                             "context_pack": {"boundary": entry.get("boundary"), "evidence_ids": entry.get("evidence_ids")}},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}

    # precondition gate (brief.map_state, programmatic)
    pc = check_preconditions(mod, brief_state)
    if not pc.get("ok"):
        return {"status": "precondition_failed", "route": {"recipe_id": rec.get("id")},
                "escalate": {"level": "precondition_failed", "reason": "brief.map_state precondition mismatch",
                             "problems": pc["problems"],
                             "context_pack": {"boundary": entry.get("boundary")}},
                "elapsed_ms": round((time.monotonic() - t0) * 1000)}

    # execute
    try:
        out = mod.run(params)
    except Exception as e:  # noqa: BLE001
        out = {"status": "failed", "escalate": {"level": "failed",
               "reason": f"{type(e).__name__}: {e}"[:300]}}
    out.setdefault("route", {})
    out["route"].update({"recipe_id": rec.get("id"), "entry_id": r["entry_id"],
                         "matched_tags": r.get("matched_tags"), "probe": {k: v for k, v in p.items() if k != "detail"}})
    out.setdefault("elapsed_ms", round((time.monotonic() - t0) * 1000))
    return out


def _mark_drifted(entry_id: str) -> None:
    idx = load_index()
    e = idx["entries"].get(entry_id)
    if e and e.get("status") == "verified":
        e["status"] = "drifted"
        e["drifted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        save_index(idx)


# --------------------------------------------------------------------------- pipeline composer

def run_pipeline(specs: list[dict[str, Any]], confirm: bool = False,
                 brief_state: dict[str, Any] | None = None, parallel: bool = True) -> dict[str, Any]:
    """Compose recipes declaratively: [{"intent": "...", "params": {...}}, ...].

    Independent specs (no param threading via "from_step") run concurrently when parallel=True.
    A spec may reference an earlier step's outputs via params {"from_step": <index>, "key": "<outputs key>"}.
    First failure short-circuits with a full partial report.
    """
    t0 = time.monotonic()
    results: list[dict[str, Any] | None] = [None] * len(specs)

    def thread_params(i: int, spec: dict[str, Any]) -> dict[str, Any] | None:
        p = dict(spec.get("params") or {})
        fs = p.pop("from_step", None)
        if fs is not None:
            prev = results[int(fs)]
            if not prev or prev.get("status") != "completed":
                return None
            p[str(spec.get("key", "carry"))] = (prev.get("outputs") or {}).get(str(spec.get("key", "carry")))
        return p

    if parallel:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=min(4, max(1, len(specs)))) as ex:
            futs = {}
            for i, spec in enumerate(specs):
                p = thread_params(i, spec)
                if p is None:
                    continue
                # confirm gate enforced per-spec inside run()
                futs[ex.submit(run, spec["intent"], p, confirm, brief_state)] = i
            for fut, i in futs.items():
                results[i] = fut.result()
    else:
        for i, spec in enumerate(specs):
            p = thread_params(i, spec)
            if p is None:
                results[i] = {"status": "partial", "escalate": {"reason": f"dependency step {spec.get('from_step')} not completed"}}
                continue
            results[i] = run(spec["intent"], p, confirm, brief_state)

    failed = next((i for i, r in enumerate(results) if r and r.get("status") not in ("completed", "skipped")), None)
    return {"status": "completed" if all(r and r.get("status") == "completed" for r in results) else "partial",
            "pipeline": results, "failed_step": failed,
            "escalate": results[failed].get("escalate") if failed is not None else None,
            "elapsed_ms": round((time.monotonic() - t0) * 1000)}


# --------------------------------------------------------------------------- L3 writeback

def record_resolution(tags: list[str], used_tools: list[str], recipe_skeleton: dict[str, Any] | None = None,
                      summary: str = "") -> dict[str, Any]:
    """L2 writeback hook: after the LLM walks a new chain to completion, record it as a
    drafted recipe candidate. Skeleton fields: intent_tags/intent/preconditions/steps.
    Same-tag occurrences >= 2 promote the draft hint to 'solidify now'.
    """
    tags = [t.strip() for t in tags if t.strip()]
    entry_id = f"draft.{tags[0] if tags else 'untagged'}_{int(time.time())}"
    idx = load_index()
    idx["entries"][entry_id] = {
        "domain": "draft", "status": "drafted", "intent_tags": tags,
        "summary": summary or "L2 resolution draft - solidify into a recipe when pattern repeats",
        "signature": json.dumps(used_tools, ensure_ascii=False),
        "boundary": None, "recipe_path": recipe_skeleton.get("recipe_path") if recipe_skeleton else None,
        "evidence_ids": [], "superseded_by": None, "probe_hint": None,
    }
    save_index(idx)
    occ = _occurrences(tags)
    return {"draft_id": entry_id, "routable": False,
            "solidify_hint": occ >= 2,
            "note": ("pattern repeated - solidify into tools/recipes/*.py now (L1 candidate)"
                     if occ >= 2 else "logged; auto-hint on next occurrence")}


def register(entry_id: str, domain: str, intent_tags: list[str], summary: str,
             signature: str = "", boundary: str | None = None,
             recipe_path: str | None = None, evidence_ids: list[str] | None = None,
             status: str = "verified") -> dict[str, Any]:
    """L3 writeback: AI-verified new chains land here and become L1-routable."""
    idx = load_index()
    idx["entries"][entry_id] = {
        "domain": domain, "status": status, "intent_tags": intent_tags,
        "summary": summary, "signature": signature, "boundary": boundary,
        "recipe_path": recipe_path, "evidence_ids": evidence_ids or [],
        "superseded_by": None, "probe_hint": None,
    }
    save_index(idx)
    return {"registered": entry_id, "routable": bool(recipe_path)}
