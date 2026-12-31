"""Offline tests for the high-level 7800 IO bridge (no game needed)."""
from __future__ import annotations

import os
import time

import pytest

import minworld_mcp.official_bridge as ob
from minworld_mcp.official_mcp import OfficialMCPError


class FakeOM:
    """Minimal stand-in for OfficialMCPClient.call_tool."""

    def __init__(self, handlers=None, available=True):
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict]] = []
        self.available = available
        self.url = "http://127.0.0.1:7800/mcp"
        self.timeout = 30.0

    def is_available(self):
        return self.available

    def call_tool(self, name, args=None, timeout=None):
        self.calls.append((name, dict(args or {})))
        h = self.handlers.get(name)
        if h is None:
            return {"ok": True, "_is_error": False}
        if isinstance(h, Exception):
            raise h
        if callable(h):
            return h(args or {})
        return h

    def list_tools(self):
        return [{"name": "ping"}, {"name": "create_script_component"}]


def _patch_om(monkeypatch, fake):
    monkeypatch.setattr(ob, "_om", lambda timeout=30.0: fake)


def test_status_ok(monkeypatch):
    fake = FakeOM({"mcp_status": {"prefab_logged_on": True, "uin": 42, "libs": [{"prefab_count": 0}]}})
    _patch_om(monkeypatch, fake)
    st = ob.status()
    assert st["ok"] is True and st["reachable"] is True
    assert st["uin"] == 42 and st["tools_count"] == 2


def test_status_offline(monkeypatch):
    fake = FakeOM({}, available=False)
    _patch_om(monkeypatch, fake)
    st = ob.status()
    assert st["ok"] is False
    assert st["error"]["code"] == "OFFICIAL_MCP_OFFLINE" and st["error"]["retryable"] is True


def test_offline_exception_maps_to_error(monkeypatch):
    fake = FakeOM({"list_map_resources": OfficialMCPError("OFFICIAL_MCP_OFFLINE", "down")})
    _patch_om(monkeypatch, fake)
    r = ob.resources(action="list")
    assert r["ok"] is False and r["error"]["code"] == "OFFICIAL_MCP_OFFLINE"


def test_tool_error_mapping(monkeypatch):
    fake = FakeOM({"list_map_resources": {"_is_error": True, "error": "not logged on; call init_session first"}})
    _patch_om(monkeypatch, fake)
    r = ob.resources(action="list")
    assert r["ok"] is False and r["error"]["code"] == "SESSION_UNAVAILABLE"
    assert r["error"]["retryable"] is True

    fake2 = FakeOM({"list_map_resources": {"_is_error": True, "error": "invalid limit argument"}})
    _patch_om(monkeypatch, fake2)
    r2 = ob.resources(action="list")
    assert r2["ok"] is False and r2["error"]["code"] == "INVALID_PARAMS"


def test_resources_list_and_scripts_filter(monkeypatch):
    payload = {"total": 2, "raw_total": 2, "resources": [
        {"id": "script_1", "uuid": "script_1", "name": "Runner", "assetType": "SCRIPT",
         "firstClassifyString": "世界组件", "secondClassifyString": "自定义"},
        {"id": "prefab_1", "uuid": "prefab_1", "name": "House", "assetType": "PREFAB",
         "firstClassifyString": "模型", "secondClassifyString": "建筑"},
    ]}
    fake = FakeOM({"list_map_resources": payload, "get_resource_info": {"found": True, "resource": {"id": "x"}}})
    _patch_om(monkeypatch, fake)

    r = ob.resources(action="list", name_contains="Run", asset_kind="script", limit=999)
    assert r["ok"] is True and len(r["resources"]) == 2
    args = fake.calls[-1][1]
    assert args["name_contains"] == "Run" and args["asset_kind"] == "script" and args["limit"] == 200

    s = ob.resources(action="scripts")
    assert [x["id"] for x in s["resources"]] == ["script_1"]

    g = ob.resources(action="get", uuid="script_1", include_file=True)
    assert g["ok"] is True and fake.calls[-1][0] == "get_resource_info"
    assert fake.calls[-1][1] == {"uuid": "script_1", "include_fileData": True}

    bad = ob.resources(action="get")
    assert bad["ok"] is False and bad["error"]["code"] == "INVALID_PARAMS"
    assert ob.resources(action="weird")["error"]["code"] == "INVALID_PARAMS"


def test_ensure_session_auto_init(monkeypatch):
    state = {"logged": False}

    def mcp_status(_args):
        return {"prefab_logged_on": state["logged"], "libs": []}

    def init_session(args):
        assert args == {"owid": 31024076992189}
        state["logged"] = True
        return {"_is_error": True, "error": "SkillConfigAssetService is not registered"}  # 部分失败仍算登录成功

    fake = FakeOM({"mcp_status": mcp_status, "init_session": init_session, "list_prefabs": {"prefabs": {}, "total": 0}})
    _patch_om(monkeypatch, fake)
    monkeypatch.setattr(ob, "guess_owid", lambda: 31024076992189)

    r = ob.prefabs(action="list")
    assert r["ok"] is True and r["total"] == 0
    assert any(name == "init_session" for name, _ in fake.calls)


def test_session_failure_reports_error(monkeypatch):
    fake = FakeOM({"mcp_status": {"prefab_logged_on": False}, "init_session": {"prefab_logged_on": False}})
    _patch_om(monkeypatch, fake)
    monkeypatch.setattr(ob, "guess_owid", lambda: 123)
    r = ob.prefabs(action="list")
    assert r["ok"] is False and r["error"]["code"] == "SESSION_UNAVAILABLE"


def test_guess_owid_prefers_config_and_newest_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(ob, "get_config", lambda: {"official_owid": 777, "game_data_dir": str(tmp_path)})
    assert ob.guess_owid() == 777

    old = tmp_path / "w11111111111111"
    new = tmp_path / "w22222222222222"
    (tmp_path / "w0").mkdir()
    old.mkdir()
    new.mkdir()
    past = time.time() - 5000
    os.utime(old, (past, past))
    monkeypatch.setattr(ob, "get_config", lambda: {"game_data_dir": str(tmp_path)})
    assert ob.guess_owid() == 22222222222222


def test_node_remove_requires_confirm(monkeypatch):
    fake = FakeOM({"mcp_status": {"prefab_logged_on": True}, "remove_node": {"removed": True}})
    _patch_om(monkeypatch, fake)
    r = ob.node_edit("remove", prefab_uuid="p", node_uuid="n")
    assert r["ok"] is False and r["error"]["code"] == "CONFIRM_REQUIRED"
    assert not any(name == "remove_node" for name, _ in fake.calls)

    r2 = ob.node_edit("remove", prefab_uuid="p", node_uuid="n", confirm=True)
    assert r2["ok"] is True
    assert fake.calls[-1] == ("remove_node", {"prefab_uuid": "p", "node_uuid": "n", "confirm": True})


def test_node_add_and_set_props(monkeypatch):
    fake = FakeOM({"mcp_status": {"prefab_logged_on": True}})
    _patch_om(monkeypatch, fake)
    ob.node_edit("add", prefab_uuid="p", node_type="empty", name="Root", parent_uuid="parent")
    assert fake.calls[-1] == ("add_node", {"prefab_uuid": "p", "node_type": "empty", "name": "Root", "parent_uuid": "parent"})
    ob.node_edit("set_props", prefab_uuid="p", node_uuid="n", name="NewName", active=False)
    assert fake.calls[-1] == ("set_node_props", {"prefab_uuid": "p", "node_uuid": "n", "name": "NewName", "active": False})
    bad = ob.node_edit("set_props", prefab_uuid="p", node_uuid="n")
    assert bad["error"]["code"] == "INVALID_PARAMS"


def test_component_and_property(monkeypatch):
    fake = FakeOM({"mcp_status": {"prefab_logged_on": True}})
    _patch_om(monkeypatch, fake)
    ob.component_edit("add", prefab_uuid="p", node_uuid="n", component_name="ModelComp")
    assert fake.calls[-1] == ("add_component", {"prefab_uuid": "p", "node_uuid": "n", "component_name": "ModelComp"})
    bad = ob.component_edit("remove", prefab_uuid="p", node_uuid="n", component_name="ModelComp")
    assert bad["error"]["code"] == "CONFIRM_REQUIRED"
    ob.property_set("p", "n", "ModelComp", "scale", [1, 1, 1])
    assert fake.calls[-1] == ("set_property", {
        "prefab_uuid": "p", "node_uuid": "n", "component_name": "ModelComp",
        "property_name": "scale", "value": [1, 1, 1]})
    assert ob.transform_set("p", "n")["error"]["code"] == "INVALID_PARAMS"
    ob.transform_set("p", "n", position=[1, 2, 3])
    assert fake.calls[-1] == ("set_transform", {"prefab_uuid": "p", "node_uuid": "n", "position": [1, 2, 3]})


def test_ui_actions(monkeypatch):
    fake = FakeOM({"get_ui_tree": {"nodes": []}})
    _patch_om(monkeypatch, fake)
    assert ob.ui("tree", uiid="u1")["ok"] is True
    ob.ui("add", uiid="u1", ui_type="label", name="Title", parent_id="root", attrs={"text": "hi"})
    assert fake.calls[-1] == ("add_ui_node", {"uiid": "u1", "ui_type": "label", "name": "Title",
                                               "parent_id": "root", "attrs": {"text": "hi"}})
    ob.ui("set_prop", uiid="u1", node_id="n1", prop="text", value="hello")
    assert fake.calls[-1] == ("set_ui_component_property", {"uiid": "u1", "node_id": "n1", "property": "text", "value": "hello"})
    assert ob.ui("remove", uiid="u1", node_id="n1")["error"]["code"] == "CONFIRM_REQUIRED"
    ob.ui("save", uiid="u1")
    assert fake.calls[-1] == ("save_ui_project", {"uiid": "u1"})
    assert ob.ui("tree")["error"]["code"] == "INVALID_PARAMS"


def test_blueprints(monkeypatch):
    fake = FakeOM({"list_blueprints": {"blueprints": []}, "place_blueprint": {"placed": True}})
    _patch_om(monkeypatch, fake)
    ob.blueprint("list", name_contains="塔", params={"limit": 5, "bogus": 1})
    assert fake.calls[-1] == ("list_blueprints", {"limit": 5, "name_contains": "塔"})
    ob.blueprint("place", key="bp1", x=1, y=2, z=3, rotate=90, replace_all=True)
    args = fake.calls[-1][1]
    assert fake.calls[-1][0] == "place_blueprint"
    assert args["key"] == "bp1" and (args["x"], args["y"], args["z"]) == (1, 2, 3)
    assert args["rotate"] == 90 and args["replaceAll"] is True


def test_script_upsert_validation_and_reuse(monkeypatch):
    fake = FakeOM({"list_map_resources": {"resources": [
        {"id": "mw_mcp_runner", "name": "MiniWorldMCP_Runner", "assetType": "SCRIPT"}]},
        "create_script_component": {"runtime_started": True, "world_saved": True,
                                    "attached_to_world": True, "resource_found": True}})
    _patch_om(monkeypatch, fake)
    monkeypatch.setattr(ob, "validate_lua", lambda code, snippet=False: (False, "unexpected symbol"))
    bad = ob.script_upsert("return (", name="X")
    assert bad["ok"] is False and bad["error"]["code"] == "LUA_SYNTAX"
    assert not any(n == "create_script_component" for n, _ in fake.calls)

    monkeypatch.setattr(ob, "validate_lua", lambda code, snippet=False: (True, ""))
    ok = ob.script_upsert('return "hi"', name="MiniWorldMCP_Runner", uiid="")
    assert ok["ok"] is True and ok["reused_existing"] is True and ok["uiid"] == "mw_mcp_runner"
    name, args = fake.calls[-1]
    assert name == "create_script_component" and args["uiid"] == "mw_mcp_runner"
    assert args["code"] == 'return "hi"' and args["run_env"] == "run_and_edit" and args["run_in_editor"] is True


def test_lua_run_is_submit_only(monkeypatch):
    fake = FakeOM({"create_script_component": {"runtime_started": True, "world_saved": True,
                                                 "attached_to_world": True, "resource_found": True}})
    _patch_om(monkeypatch, fake)
    monkeypatch.setattr(ob, "validate_lua", lambda code, snippet=False: (True, ""))
    r = ob.lua_run("return 1")
    assert r["ok"] is True and r["execution"] == "submitted_via_7800" and r["readback"] == "none"
    name, args = fake.calls[-1]
    assert name == "create_script_component" and args["uiid"] == "mw_mcp_runner"
    assert "return 1" in args["code"] and "pcall(function()" in args["code"]
    assert args["code"].rstrip().endswith("return Script")


def test_ensure_session_uses_explicit_owid_and_retries(monkeypatch):
    state = {"logged": False, "init_calls": 0}

    def mcp_status(_args):
        return {"prefab_logged_on": state["logged"]}

    def init_session(args):
        state["init_calls"] += 1
        assert args == {"owid": 999}
        if state["init_calls"] >= 2:  # 第一次模拟瞬时失败，第二次成功
            state["logged"] = True
        return {"_is_error": False}

    fake = FakeOM({"mcp_status": mcp_status, "init_session": init_session,
                   "list_prefabs": {"prefabs": {}, "total": 0}})
    _patch_om(monkeypatch, fake)
    monkeypatch.setattr(ob, "guess_owid", lambda: 111)  # 显式 owid 必须优先于推断值
    r = ob.prefabs(action="list", owid=999)
    assert r["ok"] is True
    assert state["init_calls"] == 2


def test_owid_candidates_sorted_and_unknown_message(monkeypatch, tmp_path):
    old = tmp_path / "w11111111111111"
    new = tmp_path / "w22222222222222"
    (tmp_path / "w0").mkdir()
    old.mkdir()
    new.mkdir()
    past = time.time() - 5000
    os.utime(old, (past, past))
    monkeypatch.setattr(ob, "get_config", lambda: {"game_data_dir": str(tmp_path)})
    cands = ob.owid_candidates(limit=5)
    assert [c["owid"] for c in cands] == [22222222222222, 11111111111111]

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(ob, "get_config", lambda: {"game_data_dir": str(empty)})
    fake = FakeOM({"mcp_status": {"prefab_logged_on": False}})
    _patch_om(monkeypatch, fake)
    r = ob.prefabs(action="list")
    assert r["ok"] is False and r["error"]["code"] == "OWID_UNKNOWN"
    assert "official_owid" in r["error"]["message"]
