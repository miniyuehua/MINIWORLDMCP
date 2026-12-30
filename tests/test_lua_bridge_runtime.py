"""End-to-end Lua bridge tests running real bridge.lua inside Lua 5.1 and LuaJIT 2.1.

Main thread exclusively drives the Lua VM periodic callback (like the game main thread),
while a Python worker thread talks to it strictly through the filesystem FileBridge.
"""
from __future__ import annotations

import shutil
import tempfile
import threading
import time
from pathlib import Path

from lupa.lua51 import LuaRuntime as Lua51Runtime
from lupa.luajit21 import LuaRuntime as LuaJITRuntime

from minworld_mcp import bridge as bridge_mod
from minworld_mcp import config as cfg_mod
from minworld_mcp.bridge import FileBridge

MOCKS_PATH = Path(__file__).resolve().parent / "lua_mocks.lua"


def _run_case(runtime_cls, sandbox_mode: bool):
    tmp = Path(tempfile.mkdtemp(prefix="mw_mcp_test_"))
    orig_cfg_path = cfg_mod.CONFIG_PATH
    orig_runtime_dir = cfg_mod.RUNTIME_DIR
    cwd_beacon = Path.cwd() / "mw_mcp_beacon.json"
    cwd_probe = Path.cwd() / "mw_mcp_probe.tmp"
    pre_existing = {p: p.read_bytes() if p.exists() else None for p in (cwd_beacon, cwd_probe)}
    orig_bridge_get_cfg = bridge_mod.get_config
    try:
        # 完全隔离持久化配置与 token 目录，不污染仓库 runtime/config.json
        cfg_mod.CONFIG_PATH = tmp / "runtime" / "config.json"
        cfg_mod.RUNTIME_DIR = tmp / "runtime"
        real_bridge = tmp / "bridge_default"
        stdio_root = tmp / "sandbox_stdio_root"
        real_bridge.mkdir(parents=True)
        stdio_root.mkdir(parents=True)

        forbidden = "C:/Forbidden/MwMcpBridge"
        cfg = cfg_mod.get_config()
        cfg["bridge_dir"] = forbidden if sandbox_mode else str(real_bridge).replace("\\", "/")
        cfg["poll_interval"] = 0.05
        cfg["command_timeout"] = 6.0
        cfg["game_data_dir"] = str(stdio_root)
        cfg["game_install_dir"] = str(stdio_root)
        cfg_mod.update_config(cfg)

        cfg_override = dict(cfg_mod.get_config())
        bridge_mod.get_config = lambda: cfg_override

        L = runtime_cls()
        sb = str(stdio_root).replace("\\", "/") if sandbox_mode else ""
        mock_code = MOCKS_PATH.read_text(encoding="utf-8").replace("__SANDBOX_ROOT__", sb)
        L.execute(mock_code)

        script_text = cfg_mod.get_lua_script()
        L.globals()["__bridge_chunk"] = script_text
        L.execute("__Script = assert(loadstring(__bridge_chunk))()")
        host = L.globals()["__make_host"]()
        L.globals()["__Script"]["OnStart"](host)

        done_event = threading.Event()
        worker_errors = []
        results = {}

        def worker():
            try:
                fb = FileBridge(bridge_dir=cfg["bridge_dir"], token=cfg_mod.get_channel_token(), timeout=6.0)
                deadline = time.time() + 5
                while time.time() < deadline and not fb.status()["online"]:
                    time.sleep(0.05)
                st = fb.status()
                assert st["online"], f"Bridge offline in sandbox_mode={sandbox_mode}: {st}"

                # 1. ping
                pong = fb.call("ping", {}, timeout=5)
                assert pong["pong"] is True and pong["host_uin"] == 1528213181, pong

                # 2. lua exec
                r = fb.call("lua", {"code": "return 21*2, {hello='world'}"}, timeout=5)
                assert r["success"] is True, r
                assert r["results"][0] == 42, r
                assert r["results"][1]["hello"] == "world", r

                # 3. set_model 候选回退（第一个返回 false，第二个 true）
                sm = fb.call("set_model", {
                    "target": "host_player",
                    "candidates": ["bad_model", "UGCObj_123456789012"],
                    "method": "auto",
                }, timeout=5)
                assert sm["success"] is True and sm["model_str"] == "UGCObj_123456789012", sm

                # 4. attach_model
                am = fb.call("attach_model", {"target": "host_player", "model": "mob_3419", "bone_name": "head"}, timeout=5)
                assert am["success"] is True, am

                # 5. place_blocks 分帧建造（box 3x3x3 = 27 格）
                job = fb.call("place_blocks", {"box": {"x1": 0, "y1": 0, "z1": 0, "x2": 2, "y2": 2, "z2": 2}, "color": 0xFF0000}, timeout=5)
                assert job["success"] and job["total"] == 27, job
                js = {}
                for _ in range(80):
                    js = fb.call("job_status", {"job_id": job["job_id"]}, timeout=5)
                    if js.get("finished"):
                        break
                    time.sleep(0.02)
                assert js["finished"] and js["done"] == 27 and js["failed"] == 0, js
                cnt = fb.call("lua", {"code": "return __placed_count"}, timeout=5)
                results["placed"] = cnt["results"][0]

                # 6. probe
                pr = fb.call("probe", {}, timeout=5)
                assert pr["globals_types"]["json"] == "table"
                assert pr["io_report"]["directories"]
            except Exception:
                import traceback
                worker_errors.append(traceback.format_exc())
            finally:
                done_event.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        fn = L.globals()["__periodic_fn"]
        while not done_event.wait(timeout=0.02):
            fn()
        t.join(timeout=10)
        if worker_errors:
            raise AssertionError(worker_errors[0])
        assert results.get("placed") == 27, f"expected 27 blocks placed once, got {results}"
    finally:
        bridge_mod.get_config = orig_bridge_get_cfg
        cfg_mod.CONFIG_PATH = orig_cfg_path
        cfg_mod.RUNTIME_DIR = orig_runtime_dir
        for p, content in pre_existing.items():
            if content is None and p.exists():
                p.unlink()
            elif content is not None:
                p.write_bytes(content)
        shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_on_lua51_normal():
    _run_case(Lua51Runtime, sandbox_mode=False)


def test_bridge_on_luajit_normal():
    _run_case(LuaJITRuntime, sandbox_mode=False)


def test_bridge_on_luajit_sandbox_redirect():
    """沙盒拒绝写绝对路径，只允许写 getStdioRoot()，MCP 自动定位重定向目录并正常通信。"""
    _run_case(LuaJITRuntime, sandbox_mode=True)


if __name__ == "__main__":
    test_bridge_on_lua51_normal()
    test_bridge_on_luajit_normal()
    test_bridge_on_luajit_sandbox_redirect()
    print("All Lua bridge runtime tests passed!")
