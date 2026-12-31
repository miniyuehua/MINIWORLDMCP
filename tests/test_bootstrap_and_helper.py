"""Tests for launcher helpers, coordinate recipe engine, bootstrap idempotency and input helper whitelist."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from minworld_mcp import config as cfg_mod
from minworld_mcp import input_helper, launcher, script_bootstrap as sb, winops


def test_default_recipe_validation_and_ratio_scaling():
    recipe = sb.load_recipe()
    sb.validate_recipe(recipe)
    # Default paste_bridge target is ratio (1950/2560, 1150/1494)
    a = sb.step_to_client_px({"x": 0.5, "y": 0.5, "coord_mode": "ratio"}, 2560, 1494)
    b = sb.step_to_client_px({"x": 0.5, "y": 0.5, "coord_mode": "ratio"}, 1280, 747)
    assert a == (1280, 747)
    assert b == (640, 374)

    expanded = sb.expand_recipe_steps(recipe, 2560, 1494, sections=["inject_steps", "save_steps"], bridge_script="local X=1")
    ops = [s["op"] for s in expanded]
    assert ops == ["click", "hotkey", "sleep_ms", "paste_text", "hotkey"]
    assert expanded[0]["x"] == int(round(0.76171875 * 2560))
    assert expanded[1]["combo"] == "ctrl+a"
    assert expanded[3]["text"] == "local X=1"
    assert expanded[4]["combo"] == "ctrl+s"
    # Internal metadata must not leak into helper payload
    assert all(not k.startswith("_") for s in expanded for k in s)


def test_recipe_rejects_out_of_range_and_unknown_ops():
    with pytest.raises(sb.RecipeError):
        sb.validate_step({"op": "click", "x": 1.5, "y": 0.2, "coord_mode": "ratio"})
    with pytest.raises(sb.RecipeError):
        sb.validate_step({"op": "shell_exec", "cmd": "whoami"})
    with pytest.raises(sb.RecipeError):
        sb.validate_step({"op": "sleep", "ms": 999999})


def test_recipe_manage_isolated_and_config_whitelist(tmp_path: Path):
    orig_rt_path = sb.RUNTIME_RECIPE_PATH
    orig_cfg_path = cfg_mod.CONFIG_PATH
    orig_rt_dir = cfg_mod.RUNTIME_DIR
    orig_get_cfg = cfg_mod.get_config
    try:
        sb.RUNTIME_RECIPE_PATH = tmp_path / "runtime_recipe.json"
        cfg_mod.CONFIG_PATH = tmp_path / "rt" / "config.json"
        cfg_mod.RUNTIME_DIR = tmp_path / "rt"

        r1 = sb.manage_recipe("set_step", section="run_steps", index=0,
                              step={"op": "click", "x": 500, "y": 800, "coord_mode": "client_px"},
                              client_w=2000, client_h=1000)
        assert r1["ok"]
        st = r1["section_steps"][0]
        assert st["coord_mode"] == "ratio" and st["x"] == 0.25 and st["y"] == 0.8

        with pytest.raises(sb.RecipeError):
            sb.manage_recipe("append_step", section="bad_section", step={"op": "hotkey", "combo": "ctrl+s"})
        with pytest.raises(ValueError):
            cfg_mod.update_config({"evil_key": 1})

        r2 = sb.manage_recipe("reset")
        assert r2["recipe"]["run_steps"][0]["coord_mode"] == "ratio"
        assert not sb.RUNTIME_RECIPE_PATH.exists()
    finally:
        sb.RUNTIME_RECIPE_PATH = orig_rt_path
        cfg_mod.CONFIG_PATH = orig_cfg_path
        cfg_mod.RUNTIME_DIR = orig_rt_dir


def test_dry_run_and_idempotent_bootstrap_never_touch_mouse(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("Mouse/input must never be touched in dry-run or already-online path")

    monkeypatch.setattr(winops, "click_at", boom)
    monkeypatch.setattr(winops, "set_clipboard_text", boom)
    monkeypatch.setattr(sb, "check_bridge_alive", lambda: {"online": False})
    r = sb.auto_bootstrap_bridge(dry_run=True)
    assert r["ok"] and r["stage"] == "dry_run_plan"
    assert len(r["planned_input_steps"]) >= 5
    # Text script must be summarized, not leaking 60KB into dry-run result
    assert any("Lua bridge script:" in str(s.get("text", "")) for s in r["planned_input_steps"])

    # Already-online fast path must return immediately without launching game or recipe steps
    monkeypatch.setattr(sb, "check_bridge_alive", lambda: {"online": True, "ping": {"pong": True}})
    monkeypatch.setattr(launcher, "ensure_game_window", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not launch")))
    r2 = sb.auto_bootstrap_bridge(dry_run=False)
    assert r2["ok"] and r2.get("already_online") is True


def test_input_helper_tcp_server_auth_and_whitelist():
    token = "test-token-123456"
    port_box: dict[str, int] = {}

    def run_server():
        input_helper.serve_helper(idle_timeout=5.0, max_seconds=20.0, port=0, token=token, write_info=False)

    # Use a pre-bound socket? Simpler: use fixed free port acquired then closed quickly
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def run_fixed():
        input_helper.serve_helper(idle_timeout=5.0, max_seconds=20.0, port=port, token=token, write_info=False)

    t = threading.Thread(target=run_fixed, daemon=True)
    t.start()
    # wait until server accepting
    ready = False
    for _ in range(40):
        try:
            r = input_helper._rpc(port, token, {"op": "ping"}, timeout=1.0)
            assert r["pong"] is True
            ready = True
            break
        except Exception:
            time.sleep(0.05)
    assert ready

    # Wrong token -> UNAUTHORIZED
    with pytest.raises(input_helper.HelperError) as e1:
        input_helper._rpc(port, "wrong-token", {"op": "ping"}, timeout=2.0)
    assert e1.value.code == "UNAUTHORIZED"

    # Non-whitelisted server op -> FORBIDDEN_OP
    with pytest.raises(input_helper.HelperError) as e2:
        input_helper._rpc(port, token, {"op": "exec_shell", "cmd": "dir"}, timeout=2.0)
    assert e2.value.code == "FORBIDDEN_OP"

    # Sequence with non-whitelisted step op -> INVALID_PARAMS
    with pytest.raises(input_helper.HelperError) as e3:
        input_helper._rpc(port, token, {"op": "sequence", "steps": [{"op": "shell", "cmd": "whoami"}]}, timeout=2.0)
    assert e3.value.code == "INVALID_PARAMS"

    # Shutdown cleanly
    res = input_helper._rpc(port, token, {"op": "shutdown"}, timeout=2.0)
    assert res["stopping"] is True
    t.join(timeout=5.0)
    assert not t.is_alive()


def test_official_mcp_client_proxy_and_inject(tmp_path: Path, monkeypatch):
    from minworld_mcp import official_mcp
    monkeypatch.setattr(official_mcp, "BRIDGE_COMPONENT_CACHE", tmp_path / "bridge_component.json")
    om = official_mcp.OfficialMCPClient(url="http://127.0.0.1:1/mcp")
    orig_call_tool = official_mcp.OfficialMCPClient.call_tool
    calls = []

    def fake_call_tool(name, args=None, timeout=None):
        args = args or {}
        calls.append((name, args))
        if name == "list_map_resources":
            return {"resources": []}
        if name == "create_script_component":
            return {"custom_code_saved": True, "world_saved": True, "attached_to_world": True,
                    "component": {"id": args.get("uiid") or "c999888"}}
        return {"ok": True}

    monkeypatch.setattr(official_mcp.OfficialMCPClient, "call_tool", lambda self, name, args=None, timeout=None: fake_call_tool(name, args, timeout))
    r1 = om.inject_bridge_script(code="return 1")
    assert r1["ok"] and r1["component_id"] == "c999888" and not r1["reused_existing_uiid"]
    r2 = om.inject_bridge_script(code="return 2")
    assert r2["component_id"] == "c999888" and r2["reused_existing_uiid"]
    second_create = [c for c in calls if c[0] == "create_script_component"][1]
    assert second_create[1]["uiid"] == "c999888" and second_create[1]["code"] == "return 2"

    # Destructive proxy tools require confirm=True
    monkeypatch.setattr(official_mcp.OfficialMCPClient, "call_tool", orig_call_tool)

    def fake_rpc(method, params=None, timeout=None):
        return {"content": [{"type": "text", "text": '{"deleted": true}'}], "isError": False}

    monkeypatch.setattr(om, "rpc", fake_rpc)
    r3 = om.proxy_call("delete_resource_asset", {"uuid": "abc"})
    assert r3["ok"] is False and r3["error"]["code"] == "CONFIRM_REQUIRED"
    r4 = om.proxy_call("delete_resource_asset", {"uuid": "abc"}, confirm=True)
    assert r4["ok"] is True and r4["result"].get("deleted") is True


def test_auto_bootstrap_prefers_official_headless(monkeypatch):
    from minworld_mcp import official_mcp
    monkeypatch.setattr(official_mcp.OfficialMCPClient, "is_available", lambda self: True)
    monkeypatch.setattr(
        official_mcp.OfficialMCPClient, "inject_bridge_script",
        lambda self, **kw: {"ok": True, "component_id": "c_headless_1", "custom_code_saved": True},
    )
    state = {"n": 0}

    def fake_alive():
        state["n"] += 1
        # First precheck offline; subsequent poll after official injection online
        return {"online": state["n"] > 1, "ping": {"pong": True}}

    monkeypatch.setattr(sb, "check_bridge_alive", fake_alive)
    monkeypatch.setattr(launcher, "ensure_game_window", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not launch UI")))
    r = sb.auto_bootstrap_bridge(use_official_mcp=True)
    assert r["ok"] and r["method"] == "official_mcp_headless" and r["bridge_online"] is True
    assert r["component_id"] == "c_headless_1"


def test_integrity_level_and_executables(tmp_path: Path):
    # self process integrity readable via pywin32
    import os
    il = launcher.integrity_level_of_pid(os.getpid())
    assert il["sid"].startswith("S-1-16-"), il
    procs = launcher.snapshot_game_processes()
    assert isinstance(procs, dict) and "minigameapp.exe" in procs
    (tmp_path / "MicroMiniNew.exe").write_bytes(b"MZ")
    exes = launcher.resolve_executables(str(tmp_path))
    assert exes["micro_exists"] and not exes["game_exists"]


def test_cursor_pos_v2_real_ctypes_call():
    from minworld_mcp import winops
    x, y = winops._cursor_pos_v2()
    assert isinstance(x, int) and isinstance(y, int)
