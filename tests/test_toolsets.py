"""b 路线：运行时动态工具暴露（toolsets）与 mw_toolset 测试。"""
from __future__ import annotations

import pytest

from minworld_mcp import server, toolsets

MCP = server.mcp


@pytest.fixture(autouse=True)
def _restore_full():
    yield
    toolsets.apply(MCP, "full")


def _names() -> set[str]:
    return {t.name for t in MCP._tool_manager.list_tools()}


def test_profiles_are_valid_subsets():
    all_names = {t.name for t in MCP._tool_manager.list_tools()}
    assert len(all_names) == 47  # 43 + mw_toolset + mw_plan + mw_plan_student + mw_session_bootstrap
    for pname in ("compact", "build", "debug"):
        target = toolsets._resolve(pname, all_names)
        assert target <= all_names
        assert toolsets.TOOLSET_SELF in target and "mw_brief" in target


def test_apply_compact_shrinks_surface():
    full = _names()
    r = toolsets.apply(MCP, "compact")
    assert r["ok"] is True and r["profile"] == "compact"
    now = _names()
    assert len(now) < len(full)
    # 描述压缩：compact 档的普通工具描述应短于原文
    tool = next(t for t in MCP._tool_manager.list_tools() if t.name == "mw_lua_exec")
    assert len(tool.description) < len(toolsets._snapshots["mw_lua_exec"].description)
    assert "confirm" not in tool.name


def test_apply_full_restores_everything():
    toolsets.apply(MCP, "compact")
    r = toolsets.apply(MCP, "full")
    assert r["ok"] is True
    assert _names() == set(toolsets._snapshots)
    # 完整描述被还原
    tool = next(t for t in MCP._tool_manager.list_tools() if t.name == "mw_lua_exec")
    assert tool.description == toolsets._snapshots["mw_lua_exec"].description


def test_apply_debug_keeps_gated_layers():
    r = toolsets.apply(MCP, "debug")
    now = _names()
    assert r["ok"] is True
    assert {"mw_ui_fallback", "mw_native_callv", "mw_native_probe"} <= now
    assert "mw_model_import" not in now  # 业务模型工具在 debug 档让位


def test_unknown_profile_refuses_without_mutation():
    before = _names()
    r = toolsets.apply(MCP, "nope")
    assert r["ok"] is False and r["error_code"] == "PROFILE_UNKNOWN"
    assert _names() == before


def test_current_matches_profile():
    assert toolsets.current(MCP)["profile"] == "full"
    toolsets.apply(MCP, "build")
    assert toolsets.current(MCP)["profile"] == "build"
    toolsets.apply(MCP, "full")
    assert toolsets.current(MCP)["profile"] == "full"


def test_live_tools_list_reflects_profile():
    """FastMCP list_tools（即客户端 tools/list 数据源）随档位变化。"""
    n_full = len(MCP._tool_manager.list_tools())
    toolsets.apply(MCP, "compact")
    n_compact = len(MCP._tool_manager.list_tools())
    assert n_compact < n_full
