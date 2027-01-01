"""Verify the real MCP stdio server handshakes and serves tools to any MCP client."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.test_model_tools import make_synthetic_glb

REPO = Path(__file__).resolve().parent.parent

EXPECTED_TOOLS = {
    "mw_7800_blueprints", "mw_7800_component", "mw_7800_node", "mw_7800_prefabs",
    "mw_7800_property_set", "mw_7800_resources", "mw_7800_script_set", "mw_7800_status", "mw_7800_ui",
    "mw_axis_marker", "mw_block_get", "mw_block_place_blocks", "mw_block_remove_blocks",
    "mw_fgui_act", "mw_fgui_find", "mw_fgui_hit", "mw_fgui_probe", "mw_fgui_snapshot",
    "mw_game_launch", "mw_game_state", "mw_game_status", "mw_get_config", "mw_input_helper",
    "mw_item_add_part", "mw_item_del_part", "mw_job_status", "mw_local_maps",
    "mw_lua_exec", "mw_lua_run", "mw_mcp_audit_log", "mw_model_attach", "mw_model_discover_candidates",
    "mw_model_import_auto", "mw_model_import_local_api", "mw_model_local_remove",
    "mw_model_play_anim", "mw_model_prepare_package", "mw_model_quick", "mw_model_recover",
    "mw_model_remove_part", "mw_model_set", "mw_asset_registry", "mw_scene_commit",
    "mw_native_api", "mw_native_batch", "mw_native_capabilities",
    "mw_native_config", "mw_native_clear_logs", "mw_native_inject", "mw_native_log_event", "mw_native_logs", "mw_native_lua",
    "mw_native_block_write", "mw_native_slot_policy", "mw_native_callv", "mw_native_callv_slot", "mw_native_modules", "mw_native_objects", "mw_native_probe", "mw_native_rtti", "mw_native_session", "mw_native_status", "mw_native_stream", "mw_native_wait",
    "mw_native_watch", "mw_notify", "mw_official_mcp_call", "mw_official_mcp_status", "mw_official_tool",
    "mw_open_map", "mw_ping", "mw_player_get_pos", "mw_player_teleport", "mw_probe_environment",
    "mw_probe_lua_import_bindings", "mw_save_import_profile", "mw_spawn_prefab", "mw_ui_click",
    "mw_ui_coord_convert", "mw_ui_fill_file_dialog", "mw_ui_hotkey", "mw_ui_list_windows",
    "mw_ui_screenshot", "mw_ui_shot", "mw_ui_type_text", "mw_update_config", "mw_world_coords", "mw_world_to_screen",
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
            assert len(names) == 88
            assert "mw_model_import_local_api" in names and "mw_model_local_remove" in names
            assert names == EXPECTED_TOOLS, f"tool set mismatch: extra={names - EXPECTED_TOOLS}, missing={EXPECTED_TOOLS - names}"
            assert not (names & REMOVED_FILE_BRIDGE_TOOLS)
            # 校验所有工具都声明了 MCP 行为注解
            for t in tools.tools:
                assert t.annotations is not None, f"tool {t.name} missing ToolAnnotations"

            # 1. 非游戏工具：模型离线打包
            glb = tmp_dir / "box.glb"
            make_synthetic_glb(glb, height=1.0)
            r1 = await session.call_tool("mw_model_prepare_package", {"input_path": str(glb), "target_height": 2.0})
            assert not r1.isError
            assert "import_file" in r1.content[0].text and "glb_direct" in r1.content[0].text
            assert r1.structuredContent and r1.structuredContent.get("ok") is True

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

            # 2c. 移除死路后的离线 FGUI 探测：同样结构化 offline 返回而非异常崩溃
            r2c = await session.call_tool("mw_fgui_probe", {})
            assert not r2c.isError and r2c.structuredContent.get("offline") is True

            # 2d. 功能开关：离线 get 结构化返回；set 传未知功能名被立即拒绝（不触桥）
            r2d = await session.call_tool("mw_native_config", {"action": "get"})
            assert not r2d.isError
            assert r2d.structuredContent.get("offline") is True and "127.0.0.1:7801" in r2d.content[0].text
            r2e = await session.call_tool("mw_native_config", {"action": "set", "features": {"nope": False}})
            assert not r2e.isError and r2e.structuredContent["error"]["code"] == "BAD_REQUEST"

            # 3. 列出桌面窗口工具可用
            r4 = await session.call_tool("mw_ui_list_windows", {})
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
