"""Real Lua 5.1 / LuaJIT VM tests for FGUI internal UI driving and the multi-space coordinate model."""
from __future__ import annotations

import json
import os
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


def _run_case(runtime_cls):
    tmp = Path(tempfile.mkdtemp(prefix="mw_mcp_coord_test_"))
    orig_cfg_path, orig_rt_dir = cfg_mod.CONFIG_PATH, cfg_mod.RUNTIME_DIR
    orig_get_cfg = bridge_mod.get_config
    orig_cwd = Path.cwd()
    try:
        os.chdir(tmp)
        cfg_mod.CONFIG_PATH = tmp / "runtime" / "config.json"
        cfg_mod.RUNTIME_DIR = tmp / "runtime"
        real_bridge = tmp / "bridge"
        real_bridge.mkdir(parents=True)
        cfg = cfg_mod.get_config()
        cfg["bridge_dir"] = str(real_bridge).replace("\\", "/")
        cfg["poll_interval"] = 0.05
        cfg_mod.update_config(cfg)
        cfg_override = dict(cfg_mod.get_config())
        bridge_mod.get_config = lambda: cfg_override

        L = runtime_cls()
        L.execute(MOCKS_PATH.read_text(encoding="utf-8").replace("__SANDBOX_ROOT__", ""))
        L.globals()["__bridge_chunk"] = cfg_mod.get_lua_script()
        L.execute("__Script = assert(loadstring(__bridge_chunk))()")
        host = L.globals()["__make_host"]()
        L.globals()["__Script"]["OnStart"](host)

        done_event = threading.Event()
        errors = []

        def worker():
            try:
                fb = FileBridge(bridge_dir=cfg["bridge_dir"], token=cfg_mod.get_channel_token(), timeout=6.0)
                deadline = time.time() + 5
                while time.time() < deadline and not fb.status()["online"]:
                    time.sleep(0.05)
                assert fb.status()["online"]

                # 1. FGUI 能力探测
                pr = fb.call("ui_probe", {}, timeout=5)
                assert pr["success"] and pr["caps"]["fgui_roots"] >= 1, pr
                assert pr["roots"][0]["simulateClick"] is True, pr
                assert pr["roots"][0]["w"] == 1280 and pr["roots"][0]["h"] == 720

                # 2. 语义查找：FGUI 全局逻辑矩形计算（panel(100,80) + btn(40,30) = (140,110)）
                f = fb.call("ui_find", {"text": "导入外部资源"}, timeout=5)
                assert f["count"] == 1, f
                m = f["matches"][0]
                assert m["rect"]["x"] == 180 and m["rect"]["y"] == 140, m["rect"]
                assert m["path"].startswith("groot/"), m["path"]

                # 3. 引擎内 simulateClick 点击：绕开 OS 鼠标，直接触发按钮回调
                act = fb.call("ui_act", {"target": m, "op": "click"}, timeout=5)
                assert act["success"] and act["bypass_uipi"] is True, act
                clicked_cnt = fb.call("lua", {"code": "return __import_btn_clicks"}, timeout=5)
                assert clicked_cnt["results"][0] == 1, clicked_cnt

                # 4. 敏感词守卫：删除按钮未 confirm 拒绝点击，confirm=true 后放行
                fd = fb.call("ui_find", {"text": "删除资源"}, timeout=5)
                target_d = fd["matches"][0]
                guard = fb.call("ui_act", {"target": target_d, "op": "click"}, timeout=5)
                assert guard["success"] is False and guard["error_code"] == "CONFIRM_REQUIRED", guard
                ok_guard = fb.call("ui_act", {"target": target_d, "op": "click", "confirm": True}, timeout=5)
                assert ok_guard["success"] is True

                # 5. 输入框 set：同时写 setText 与原生 getFuiInput():setText
                fi = fb.call("ui_find", {"cls": "GTextInput"}, timeout=5)
                s_act = fb.call("ui_act", {"target": fi["matches"][0], "op": "set", "text": "sword.glb"}, timeout=5)
                assert s_act["success"] is True and s_act["text_applied"] == "sword.glb", s_act

                # 6. STALE_REF 保护：节点树在旧路径换了另一个按钮后，旧 ref 不得误点新节点
                fb.call("lua", {"code": "__btn_import._name = 'btn_other'; __btn_import._text = '别的按钮'"}, timeout=5)
                stale = fb.call("ui_act", {"target": m, "op": "click"}, timeout=5)
                assert stale["success"] is False and stale["error_code"] == "STALE_REF", stale

                # 7. 坐标换算闭环：fgui(1280x720) -> client_px(1920x1080, origin 32,48) -> screen_px 与逆变换
                conv = fb.call("ui_coord_convert", {
                    "space": "fgui", "x": 640, "y": 360,
                    "client_w": 1920, "client_h": 1080, "client_origin_x": 32, "client_origin_y": 48,
                }, timeout=5)
                assert conv["success"], conv
                assert abs(conv["client_px"]["x"] - 960) < 1e-6 and abs(conv["client_px"]["y"] - 540) < 1e-6, conv
                assert abs(conv["screen_px"]["x"] - 992) < 1e-6 and abs(conv["screen_px"]["y"] - 588) < 1e-6, conv
                back = fb.call("ui_coord_convert", {
                    "space": "screen_px", "x": 992, "y": 588,
                    "client_w": 1920, "client_h": 1080, "client_origin_x": 32, "client_origin_y": 48,
                }, timeout=5)
                assert abs(back["fgui"]["x"] - 640) < 1e-6 and abs(back["fgui"]["y"] - 360) < 1e-6, back

                # 8. 三维 world/block 坐标与相对朝向偏移
                c1 = fb.call("world_coords", {"op": "convert", "space": "block", "x": 1, "y": 2, "z": 3}, timeout=5)
                assert c1["world"] == {"x": 1.5, "y": 2.5, "z": 3.5}, c1
                rel = fb.call("world_coords", {"op": "relative", "target": "host_player", "forward": 3, "right": 0, "up": 1, "yaw_deg": 0}, timeout=5)
                # Actor:GetPosition = (10,20,30)，yaw=0 forward=(0,0,+1) => (10, 21, 33)
                assert abs(rel["world"]["x"] - 10) < 1e-6 and abs(rel["world"]["y"] - 21) < 1e-6 and abs(rel["world"]["z"] - 33) < 1e-6, rel

                # 9. 相机投影与三维轴标定
                proj = fb.call("world_to_screen", {"x": 4, "y": 5, "z": 6}, timeout=5)
                assert proj["success"] and proj["result"]["x"] == 8, proj
                mk = fb.call("axis_marker", {"op": "place", "x": 10, "y": 20, "z": 30, "length": 2}, timeout=5)
                assert mk["success"] and mk["placed"] == 7, mk
                mc = fb.call("axis_marker", {"op": "clear", "group_id": mk["group_id"]}, timeout=5)
                assert mc["cleared"] == 7, mc

                # 10. official_tool 模块路径白名单
                bad = fb.call("official_tool", {"module": "os"}, timeout=5)
                assert bad["success"] is False and bad["error_code"] == "INVALID_PARAMS"

                # 11. deadline_ms 过期指令丢弃测试（直接注入过期命令，不进 bridge.call）
                before_placed = fb.call("lua", {"code": "return __placed_count"}, timeout=5)["results"][0]
                cmd_name = "cmd_expired_deadline_test.json"
                bdir = Path(fb.discover_channels()[0])
                (bdir / cmd_name).write_text(json.dumps({
                    "id": "expired_deadline_test", "action": "place_blocks",
                    "params": {"blocks": [{"x": 1, "y": 1, "z": 1}]}, "deadline_ms": 1000,
                }), encoding="utf-8")
                idx_p = bdir / "cmd_index.json"
                idx_data = json.loads(idx_p.read_text(encoding="utf-8")) if idx_p.exists() else {"files": []}
                idx_data["files"] = [cmd_name]
                idx_p.write_text(json.dumps(idx_data), encoding="utf-8")
                res_p = bdir / "res_expired_deadline_test.json"
                deadline2 = time.time() + 5
                expired_res = None
                while time.time() < deadline2:
                    if res_p.exists():
                        try:
                            d = json.loads(res_p.read_text(encoding="utf-8"))
                            if d.get("done"):
                                expired_res = d["result"]
                                break
                        except Exception:
                            pass
                    time.sleep(0.03)
                assert expired_res is not None and expired_res.get("error_code") == "COMMAND_EXPIRED", expired_res
                after_placed = fb.call("lua", {"code": "return __placed_count"}, timeout=5)["results"][0]
                assert after_placed == before_placed
            except Exception:
                import traceback
                errors.append(traceback.format_exc())
            finally:
                done_event.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        fn = L.globals()["__periodic_fn"]
        while not done_event.wait(timeout=0.02):
            fn()
        t.join(timeout=10)
        if errors:
            raise AssertionError(errors[0])
    finally:
        bridge_mod.get_config = orig_get_cfg
        cfg_mod.CONFIG_PATH, cfg_mod.RUNTIME_DIR = orig_cfg_path, orig_rt_dir
        os.chdir(orig_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


def test_coordinates_and_fgui_lua51():
    _run_case(Lua51Runtime)


def test_coordinates_and_fgui_luajit():
    _run_case(LuaJITRuntime)
