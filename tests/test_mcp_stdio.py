"""Verify the real MCP stdio server handshakes and serves tools to any MCP client."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.test_model_tools import make_synthetic_glb

REPO = Path(__file__).resolve().parent.parent


async def _run_client_test(tmp_dir: Path):
    clean_env = dict(__import__("os").environ)
    clean_env["MW_BRIDGE_DIR"] = str(tmp_dir / "empty_bridge_dir")
    clean_env["MW_RUNTIME_DIR"] = str(tmp_dir / "isolated_runtime")  # 与真实运行环境隔离（避免命中在线原生桥/7800）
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
            expected = {
                "mw_bridge_status", "mw_bridge_get_script", "mw_ping", "mw_lua_exec",
                "mw_model_prepare_package", "mw_model_import_auto", "mw_model_set",
                "mw_model_attach", "mw_model_play_anim", "mw_item_add_part",
                "mw_ui_screenshot", "mw_ui_click", "mw_ui_fill_file_dialog",
                "mw_block_place_blocks", "mw_block_get", "mw_block_remove_blocks", "mw_spawn_prefab", "mw_save_import_profile",
                "mw_fgui_probe", "mw_fgui_find", "mw_fgui_act", "mw_ui_coord_convert",
                "mw_ui_shot", "mw_world_coords", "mw_axis_marker", "mw_official_tool",
                "mw_game_status", "mw_game_launch", "mw_input_helper", "mw_editor_live_view",
                "mw_script_recipe", "mw_script_auto_install",
                "mw_official_mcp_status", "mw_official_mcp_call", "mw_script_inject_official",
                "mw_lua_run",
                "mw_7800_status", "mw_7800_resources", "mw_7800_prefabs", "mw_7800_node",
                "mw_7800_component", "mw_7800_property_set", "mw_7800_ui",
                "mw_7800_blueprints", "mw_7800_script_set",
                "mw_native_status", "mw_native_inject", "mw_native_modules", "mw_native_lua",
                "mw_native_capabilities", "mw_native_session", "mw_native_batch",
                "mw_native_logs", "mw_native_clear_logs", "mw_native_log_event", "mw_native_api",
                "mw_native_stream", "mw_native_watch", "mw_native_wait",
                "mw_local_maps", "mw_open_map", "mw_game_state",
                "mw_mcp_audit_log", "mw_job_status",
            }
            missing = expected - names
            assert not missing, f"missing MCP tools: {missing}"
            # 校验所有工具都声明了 MCP 行为注解
            for t in tools.tools:
                assert t.annotations is not None, f"tool {t.name} missing ToolAnnotations"
            print(f"MCP stdio tools count: {len(names)}")

            # 0. 一键自动注入 dry_run：返回规划坐标而不触碰真实鼠标
            r0 = await session.call_tool("mw_script_auto_install", {"dry_run": True})
            assert not r0.isError
            assert r0.structuredContent["ok"] is True and len(r0.structuredContent["planned_input_steps"]) >= 5

            # 1. 非游戏工具：模型离线打包
            glb = tmp_dir / "box.glb"
            make_synthetic_glb(glb, height=1.0)
            r1 = await session.call_tool("mw_model_prepare_package", {"input_path": str(glb), "target_height": 2.0})
            assert not r1.isError
            txt1 = r1.content[0].text
            assert "import_file" in txt1 and "obj_zip" in txt1
            assert r1.structuredContent and r1.structuredContent.get("ok") is True

            # 2. 离线状态下调用游戏桥：应返回结构化 offline=True 而不是崩溃
            r2 = await session.call_tool("mw_ping", {})
            assert not r2.isError
            txt2 = r2.content[0].text
            assert "offline" in txt2 and "NATIVE_BRIDGE_UNAVAILABLE" in txt2
            assert "mw_bridge_get_script" not in txt2

            # 2b. 高权限 Lua 执行默认 confirm 守卫：业务拒绝 isError=False
            r2b = await session.call_tool("mw_lua_exec", {"code": "return 1"})
            assert not r2b.isError
            assert r2b.structuredContent["error"]["code"] == "CONFIRM_REQUIRED"

            # 3. 生成 Lua 桥脚本（完整内容在 structuredContent，文本块为可读摘要）
            r3 = await session.call_tool("mw_bridge_get_script", {"auto_copy": False, "include_code": True})
            assert not r3.isError
            script = r3.structuredContent["script_text"]
            assert "DoPeriodicTask" in script and "mw_mcp_beacon.json" in script
            assert "simulateClick" in script and "ui_coord_convert" in script

            # 4. 列出桌面窗口工具可用
            r4 = await session.call_tool("mw_ui_list_windows", {})
            assert not r4.isError

            # 5. 可查询日志：MCP 侧审计日志离线可用（游戏侧日志由原生桥提供）
            r5 = await session.call_tool("mw_mcp_audit_log", {"limit": 10})
            assert not r5.isError
            assert r5.structuredContent["ok"] is True and r5.structuredContent["count"] >= 1
            print("MCP stdio end-to-end test PASSED")


def test_mcp_stdio(tmp_path: Path):
    asyncio.run(_run_client_test(tmp_path))


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(_run_client_test(Path(d)))
