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
                "mw_block_place_blocks", "mw_spawn_prefab", "mw_save_import_profile",
            }
            missing = expected - names
            assert not missing, f"missing MCP tools: {missing}"
            print(f"MCP stdio tools count: {len(names)}")

            # 1. 非游戏工具：模型离线打包
            glb = tmp_dir / "box.glb"
            make_synthetic_glb(glb, height=1.0)
            r1 = await session.call_tool("mw_model_prepare_package", {"input_path": str(glb), "target_height": 2.0})
            assert not r1.isError
            txt1 = r1.content[0].text
            assert "import_file" in txt1 and "obj_zip" in txt1

            # 2. 离线状态下调用游戏桥：应返回结构化 offline=True 而不是崩溃
            r2 = await session.call_tool("mw_ping", {})
            assert not r2.isError
            txt2 = r2.content[0].text
            assert "offline" in txt2 and "mw_bridge_get_script" in txt2

            # 3. 生成 Lua 桥脚本到临时文件（不复制剪贴板以免干扰用户）
            r3 = await session.call_tool("mw_bridge_get_script", {"auto_copy": False, "include_code": True})
            assert not r3.isError
            parsed3 = json.loads(r3.content[0].text)
            payload3 = parsed3.get("result", parsed3) if isinstance(parsed3, dict) else {}
            script = payload3["script_text"]
            assert "DoPeriodicTask" in script and "mw_mcp_beacon.json" in script

            # 4. 列出桌面窗口工具可用
            r4 = await session.call_tool("mw_ui_list_windows", {})
            assert not r4.isError
            print("MCP stdio end-to-end test PASSED")


def test_mcp_stdio(tmp_path: Path):
    asyncio.run(_run_client_test(tmp_path))


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(_run_client_test(Path(d)))
