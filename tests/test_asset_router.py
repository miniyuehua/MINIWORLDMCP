"""Unit tests for the asset router (no game process needed - probes and recipes are mocked)."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
import asset_router as ar  # noqa: E402


@pytest.fixture()
def tmp_index(tmp_path, monkeypatch):
    """Isolated master index + probe cache for each test."""
    idx = {
        "version": 1, "domains": {}, "updated_at": "",
        "entries": {
            "lua_api.a": {"domain": "lua_api", "status": "verified",
                          "intent_tags": ["tag_a"], "recipe_path": None,
                          "summary": "", "boundary": None, "evidence_ids": [], "superseded_by": None},
            "lua_api.b": {"domain": "lua_api", "status": "verified",
                          "intent_tags": ["tag_b", "shared"], "recipe_path": "recipes/b.py",
                          "summary": "", "boundary": None, "evidence_ids": [], "superseded_by": None},
            "lua_api.drifted": {"domain": "lua_api", "status": "drifted",
                                "intent_tags": ["tag_c"], "recipe_path": "recipes/c.py",
                                "summary": "", "boundary": None, "evidence_ids": [], "superseded_by": None},
        },
    }
    (tmp_path / "master_index.json").write_text(json.dumps(idx), encoding="utf-8")
    monkeypatch.setattr(ar, "MASTER_INDEX", tmp_path / "master_index.json")
    monkeypatch.setattr(ar, "INTENT_LOG", tmp_path / "intent_log.jsonl")
    ar._PROBE_CACHE.clear()
    return tmp_path


def _fake_recipe(tmp_path, name="b", probe_ok=True, confirm_required=False):
    """Write a mock recipe module file."""
    probe_body = ("{'ok': True, 'status': 'verified'}" if probe_ok
                  else "{'ok': False, 'status': 'version_drift', 'reason': 'anchor gone'}")
    confirm_line = "'confirm_required': True," if confirm_required else ""
    code = f"""
RECIPE = {{'id': '{name}', 'intent_tags': ['tag_b'], 'preconditions': {{'bridge_online': True}},
          'postconditions': {{'done': True}}, {confirm_line}}}
def probe_v0(params=None):
    return {probe_body}
def run(params):
    return {{'status': 'completed', 'recipe_id': '{name}', 'steps': [], 'verify': {{}}}}
"""
    d = tmp_path / "recipes"
    d.mkdir(exist_ok=True)
    (d / f"{name}.py").write_text(code, encoding="utf-8")


def test_resolve_hits_recipe_by_tag(tmp_index):
    _fake_recipe(tmp_index)
    r = ar.resolve("tag_b")
    assert r["hit"] and r["entry_id"] == "lua_api.b"
    assert r["recipe_mod"].RECIPE["id"] == "b"


def test_resolve_miss_escalates_and_logs(tmp_index):
    r = ar.resolve("no_such_tag")
    assert not r["hit"]
    assert r["escalate"]["level"] == "capability_gap"
    assert ar.INTENT_LOG.exists()


def test_resolve_second_occurrence_hints_solidify(tmp_index):
    ar.resolve("no_such_tag")
    r2 = ar.resolve("no_such_tag")
    assert r2["escalate"]["intent_log_occurrences"] >= 2
    assert "solidifying" in (r2["escalate"].get("recipe_candidate_hint") or "")


def test_resolve_skips_drifted(tmp_index, monkeypatch):
    # drifted entry must never be routed even though tag matches
    r = ar.resolve("tag_c")
    assert not r["hit"]


def test_probe_cache_ttl(tmp_index):
    _fake_recipe(tmp_index)
    mod = ar._load_recipe(str(tmp_index / "recipes" / "b.py"))
    r1 = ar.probe(mod, "b")
    r2 = ar.probe(mod, "b")
    assert r1.get("cached") is not True and r2.get("cached") is True


def test_run_confirm_gate(tmp_index):
    _fake_recipe(tmp_index, confirm_required=True)
    out = ar.run("tag_b", {}, confirm=False, brief_state={"map_state": {"bridge_online": True}})
    assert out["status"] == "precondition_failed"
    assert out["escalate"]["level"] == "confirm_required"


def test_run_precondition_gate_reads_brief(tmp_index):
    _fake_recipe(tmp_index)
    out = ar.run("tag_b", {}, confirm=True, brief_state={"map_state": {"bridge_online": False}})
    assert out["status"] == "precondition_failed"
    assert out["escalate"]["problems"][0]["field"] == "map_state.bridge_online"


def test_run_version_drift_marks_table(tmp_index):
    _fake_recipe(tmp_index, probe_ok=False)
    out = ar.run("tag_b", {}, confirm=True, brief_state={"map_state": {"bridge_online": True}})
    assert out["status"] == "version_drift"
    idx = json.loads((tmp_index / "master_index.json").read_text(encoding="utf-8"))
    assert idx["entries"]["lua_api.b"]["status"] == "drifted"


def test_run_completed_happy_path(tmp_index):
    _fake_recipe(tmp_index)
    out = ar.run("tag_b", {}, confirm=True, brief_state={"map_state": {"bridge_online": True}})
    assert out["status"] == "completed"
    assert out["route"]["recipe_id"] == "b"


def test_pipeline_threads_outputs(tmp_index):
    _fake_recipe(tmp_index)
    out = ar.run_pipeline(
        [{"intent": "tag_b", "params": {}},
         {"intent": "tag_b", "params": {"from_step": 0, "key": "worldid"}}],
        confirm=True, brief_state={"map_state": {"bridge_online": True}}, parallel=False)
    assert out["status"] == "completed"
    assert out["pipeline"][1]["route"]["recipe_id"] == "b"


def test_register_writeback(tmp_index):
    r = ar.register("lua_api.new", "lua_api", ["tag_new"], "summary here", recipe_path="recipes/n.py")
    assert r["routable"]
    idx = json.loads((tmp_index / "master_index.json").read_text(encoding="utf-8"))
    assert idx["entries"]["lua_api.new"]["intent_tags"] == ["tag_new"]
