"""Offline tests for the native bridge client/helper plumbing (no injection, no game)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from minworld_mcp import native_bridge as nb
from minworld_mcp import native_helper as nh


class _FakeBridge(BaseHTTPRequestHandler):
    token = "t0ken"
    state = {"reachable": True, "lua_state": True}
    seen: list[dict] = []

    def log_message(self, *args):  # noqa: D401
        return

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("X-MW-Token") != self.token:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        if self.path == "/health":
            self._send(200, {"ok": True, "pid": 123, "port": self.server.server_address[1],
                             "lua_state": self.state["lua_state"]})
        elif self.path == "/modules":
            self._send(200, {"ok": True, "modules": [{"name": "lua51.dll", "base": "0x1", "size": 10}]})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.headers.get("X-MW-Token") != self.token:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        type(self).seen.append({"path": self.path, **body})
        code = body.get("code", "")
        if "boom" in code:
            self._send(200, {"ok": False, "stage": "runtime", "error": "boom"})
        else:
            self._send(200, {"ok": True, "count": 1, "results": ["hi"]})


@pytest.fixture()
def fake_bridge(tmp_path, monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _FakeBridge)
    _FakeBridge.seen = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cfg = {"port": srv.server_address[1], "token": _FakeBridge.token}
    cfg_path = tmp_path / "native_bridge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", cfg_path)
    yield srv
    srv.shutdown()
    srv.server_close()


def test_bridge_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(nh, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(nh, "BRIDGE_CONFIG_PATH", tmp_path / "native_bridge.json")
    portable = tmp_path / "portable" / "native_bridge.json"
    monkeypatch.setattr(nh, "portable_bridge_config_path", lambda: portable)
    c1 = nh.ensure_bridge_config()
    assert c1["token"] and c1["port"] == 7801
    c2 = nh.ensure_bridge_config()
    assert c2["token"] == c1["token"]  # token stable across calls
    assert (tmp_path / "native_bridge.json").exists()
    # Portable mirror is written for the DLL fallback discovery (never into the package dir)
    assert portable.exists()
    assert portable.read_text(encoding="utf-8") == (tmp_path / "native_bridge.json").read_text(encoding="utf-8")


def test_health_and_lua(fake_bridge):
    h = nb.health()
    assert h["reachable"] is True and h["lua_state"] is True
    r = nb.lua("return 'hi'")
    assert r["ok"] is True and r["results"] == ["hi"] and r["via"] == "native_bridge"
    assert _FakeBridge.seen[-1]["path"] == "/lua"
    e = nb.lua("error('boom')")
    assert e["ok"] is False and e["stage"] == "runtime"
    empty = nb.lua("   ")
    assert empty["ok"] is False


def test_status_and_try_lua(fake_bridge, monkeypatch):
    st = nb.status()
    assert st["ready"] is True and st["bridge"]["lua_state"] is True
    assert nb.try_lua("return 1")["ok"] is True
    # bridge down -> try_lua returns None (mw_lua_run falls back to 7800 submit)
    fake_bridge.shutdown()
    monkeypatch.setattr(nb, "_http", lambda *a, **k: (_ for _ in ()).throw(nb.NativeBridgeError("X", "down")))
    assert nb.try_lua("return 1") is None


def test_ensure_injected_helper_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_http", lambda *a, **k: (_ for _ in ()).throw(nb.NativeBridgeError("DOWN", "down")))
    res = nb.ensure_injected()
    assert res["ok"] is False and res["error"]["code"] == "HELPER_NOT_RUNNING"


def test_helper_whitelist_ops():
    assert nh.ALLOWED_OPS == {"ping", "status", "inject", "shutdown", "modules", "reload", "probe", "hijack"}
    assert nh.TARGET_PROCESS.lower() == "minigameapp.exe"
    assert nh.DLL_PATH.name == "mw_bridge.dll"


def test_plausible_module_base_rejects_guard_sentinels():
    # ACE hooks LoadLibraryW (-1) and LdrLoadDll (0xDEADC0DE) inside MiniGameApp.exe
    assert nh._plausible_module_base(0xFFFFFFFF) is False
    assert nh._plausible_module_base(0xDEADC0DE) is False
    assert nh._plausible_module_base(0) is False
    assert nh._plausible_module_base(0x39F680000) is True


def test_unprivileged_probe_helpers_are_bounded():
    # probe/hijack exist for diagnostics and must target the pinned process name only
    assert nh.TARGET_PROCESS == "MiniGameApp.exe"
    src = (Path(nh.__file__)).read_text(encoding="utf-8")
    assert "TARGET_PROCESS.lower()" in src
    assert "0xDEADC0DE" in src  # guard sentinel documented/handled


def test_helper_rejects_foreign_dll(tmp_path, monkeypatch):
    monkeypatch.setattr(nh, "_is_admin", lambda: True)
    monkeypatch.setattr(nh, "DLL_PATH", tmp_path / "mw_bridge.dll")
    other = tmp_path / "evil.dll"
    other.write_bytes(b"MZ")
    with pytest.raises(nh.HelperError) as ei:
        nh.inject(pid=4, dll_path=other)
    assert ei.value.code == "FORBIDDEN_DLL"


def test_helper_requires_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(nh, "_is_admin", lambda: False)
    with pytest.raises(nh.HelperError) as ei:
        nh.inject(pid=None)
    assert ei.value.code == "NOT_ADMIN"
