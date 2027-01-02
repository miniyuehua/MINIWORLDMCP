"""Verify the real MCP stdio server handshakes and serves tools to any MCP client."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO = Path(__file__).resolve().parent.parent

EXPECTED_TOOLS = {
    "mw_asset_registry",
    "mw_route_exec",
    "mw_block_get",
    "mw_block_place_blocks",
    "mw_block_remove_blocks",
    "mw_game_launch",
    "mw_game_state",
    "mw_session_bootstrap",
    "mw_game_status",
    "mw_get_config",
    "mw_job_status",
    "mw_local_maps",
    "mw_lua_exec",
    "mw_mcp_audit_log",
    "mw_model_import",
    "mw_model_local_remove",
    "mw_model_recover",
    "mw_model_set",
    "mw_native_batch",
    "mw_native_block_write",
    "mw_native_config",
    "mw_native_inject",
    "mw_native_rtti",
    "mw_native_session",
    "mw_native_slot_policy",
    "mw_native_status",
    "mw_native_wait",
    "mw_notify",
    "mw_official_tool",
    "mw_open_map",
    "mw_ping",
    "mw_player_get_pos",
    "mw_player_teleport",
    "mw_probe_environment",
    "mw_probe_lua_import_bindings",
    "mw_scene_commit",
    "mw_spawn_prefab",
    "mw_plan",
    "mw_plan_student",
    "mw_ui_screenshot",
    "mw_ui_fallback",
    "mw_ui_tree_probe",
    "mw_brief",
    "mw_native_callv",
    "mw_native_probe",
    "mw_toolset",
    "mw_update_config",
}

REMOVED_FILE_BRIDGE_TOOLS = {
    "mw_bridge_status", "mw_bridge_get_script", "mw_editor_live_view",
    "mw_script_recipe", "mw_script_auto_install", "mw_script_inject_official",
}


async def _run_client_test(tmp_dir: Path):
    clean_env = dict(__import__("os").environ)
    clean_env.pop("MW_BRIDGE_DIR", None)
    clean_env["MW_RUNTIME_DIR"] = str(tmp_dir / "isolated_runtime")  # 与真实运行环境及共享镜像严格隔离
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(REPO / "server.py")],
        cwd=str(tmp_dir),  # 故意使用非仓库 cwd，验证 AI 外壳任意工作目录下可启动
        env=clean_env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "MiniWorld MCP"

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert len(names) == 47
            assert "mw_model_import" in names and "mw_model_local_remove" in names
            assert names == EXPECTED_TOOLS, f"tool set mismatch: extra={names - EXPECTED_TOOLS}, missing={EXPECTED_TOOLS - names}"
            assert not (names & REMOVED_FILE_BRIDGE_TOOLS)
            # 校验所有工具都声明了 MCP 行为注解
            for t in tools.tools:
                assert t.annotations is not None, f"tool {t.name} missing ToolAnnotations"

            # 2. 离线状态下调用游戏桥：结构化 offline=True + NATIVE_BRIDGE_UNAVAILABLE，绝不引导回文件桥
            r2 = await session.call_tool("mw_ping", {})
            assert not r2.isError
            txt2 = r2.content[0].text
            assert "offline" in txt2 and "NATIVE_BRIDGE_UNAVAILABLE" in txt2
            assert "mw_bridge_get_script" not in txt2 and "粘贴" not in txt2

            # 2b. 高权限 Lua 执行默认 confirm 守卫：业务拒绝 isError=False
            r2b = await session.call_tool("mw_lua_exec", {"code": "return 1"})
            assert not r2b.isError
            assert r2b.structuredContent["error"]["code"] == "CONFIRM_REQUIRED"

            # 2d. 功能开关：离线 get 结构化返回；set 传未知功能名被立即拒绝（不触桥）
            r2d = await session.call_tool("mw_native_config", {"action": "get"})
            assert not r2d.isError
            assert r2d.structuredContent.get("offline") is True and "127.0.0.1:7801" in r2d.content[0].text
            r2e = await session.call_tool("mw_native_config", {"action": "set", "features": {"nope": False}})
            assert not r2e.isError and r2e.structuredContent["error"]["code"] == "BAD_REQUEST"

            # 3. 配置查询离线可用
            r4 = await session.call_tool("mw_get_config", {})
            assert not r4.isError

            # 4. 可查询日志：MCP 侧审计日志离线可用
            r5 = await session.call_tool("mw_mcp_audit_log", {"limit": 10})
            assert not r5.isError
            assert r5.structuredContent["ok"] is True and r5.structuredContent["count"] >= 1


def test_mcp_stdio(tmp_path: Path):
    asyncio.run(_run_client_test(tmp_path))


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(_run_client_test(Path(d)))
