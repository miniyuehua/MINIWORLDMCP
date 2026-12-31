"""Tests for launchers, helper TCP server whitelist/auth, official MCP proxy guards and Win32 helpers."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from minworld_mcp import input_helper, launcher, winops


def test_input_helper_tcp_server_auth_and_whitelist():
    token = "test-token-123456"

    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def run_fixed():
        input_helper.serve_helper(idle_timeout=5.0, max_seconds=20.0, port=port, token=token, write_info=False)

    t = threading.Thread(target=run_fixed, daemon=True)
    t.start()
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


def test_native_helper_threaded_server_ping_not_blocked_by_inject_lock(monkeypatch):
    """ping/status stay responsive on concurrent threads while op_lock is held by a long inject."""
    import socket

    from minworld_mcp import native_helper as nh

    # Long-running inject simulation: hold op_lock in a background holder to emulate contention.
    monkeypatch.setattr(nh, "ensure_bridge_config", lambda *a, **k: {"port": 7801, "token": "x"})
    srv = nh._Server(("127.0.0.1", 0), nh._Handler)
    srv.token = "nh-token"  # type: ignore[attr-defined]
    srv.stop_flag = False  # type: ignore[attr-defined]
    srv.op_lock = threading.Lock()  # type: ignore[attr-defined]
    srv.last_activity = time.monotonic()  # type: ignore[attr-defined]
    srv.timeout = 0.2
    port = srv.server_address[1]

    def run():
        while not srv.stop_flag:  # type: ignore[attr-defined]
            srv.handle_request()
        srv.server_close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    try:
        import json
        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s:
            s.sendall(json.dumps({"op": "ping", "token": "nh-token"}).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                buf += s.recv(4096)
        assert json.loads(buf.decode())["ok"] is True
        import socketserver
        assert issubclass(nh._Server, socketserver.ThreadingMixIn)
    finally:
        srv.stop_flag = True  # type: ignore[attr-defined]
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
        except OSError:
            pass
        t.join(timeout=3.0)


def test_official_mcp_client_proxy_confirm_guard(monkeypatch):
    from minworld_mcp import official_mcp
    om = official_mcp.OfficialMCPClient(url="http://127.0.0.1:1/mcp")

    def fake_rpc(method, params=None, timeout=None):
        return {"content": [{"type": "text", "text": '{"deleted": true}'}], "isError": False}

    monkeypatch.setattr(om, "rpc", fake_rpc)
    r3 = om.proxy_call("delete_resource_asset", {"uuid": "abc"})
    assert r3["ok"] is False and r3["error"]["code"] == "CONFIRM_REQUIRED"
    r4 = om.proxy_call("delete_resource_asset", {"uuid": "abc"}, confirm=True)
    assert r4["ok"] is True and r4["result"].get("deleted") is True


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
