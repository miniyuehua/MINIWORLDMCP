"""Offline tests for the native bridge client/helper plumbing (no injection, no game)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from minworld_mcp import native_bridge as nb
from minworld_mcp import native_helper as nh
from minworld_mcp import native_ops


class _FakeBridge(BaseHTTPRequestHandler):
    token = "t0ken"
    state = {"reachable": True, "lua_state": True, "stdlib": True}
    seen: list[dict] = []

    def log_message(self, *args):  # noqa: D401
        return

    @staticmethod
    def _required_feature(path: str) -> str | None:
        if path in ("/lua",):
            return "lua"
        if path in ("/batch",):
            return "batch"
        if path in ("/wait",):
            return "wait"
        if path in ("/watch", "/unwatch"):
            return "watch"
        if path in ("/stream",):
            return "stream"
        if path in ("/logs", "/logs/clear", "/log"):
            return "logs"
        if path in ("/api",):
            return "api"
        if path in ("/modules",):
            return "modules"
        if path in ("/session/reset",):
            return "session"
        if path in ("/config",):
            return "config"
        if path in ("/rtti", "/objects"):
            return "rtti" if path == "/rtti" else "objects"
        if path in ("/probe",):
            return "probe"
        if path in ("/callv",):
            return "callv"
        return None

    def _guard(self, path: str) -> bool:
        feat = self._required_feature(path)
        if feat and not type(self).state.get("features", {}).get(feat, True):
            self._send(403, {"ok": False, "error": "feature_disabled", "feature": feat,
                             "hint": "POST /config to re-enable", "version": "2.4"})
            return True
        return False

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
        u = urlparse(self.path)
        if self._guard(u.path):
            return
        if u.path == "/health":
            self._send(200, {"ok": True, "pid": 123, "port": self.server.server_address[1],
                             "lua_state": self.state["lua_state"],
                             "version": "2.1", "protocol": 2,
                             "features": {"sessions": True, "batch": True, "api_reflect": True,
                                          "logs": True, "lua_timeout": True, "stream": True,
                                          "watch": True, "wait": True}})
        elif u.path == "/capabilities":
            self._send(200, {"ok": True, "name": "mw_bridge", "version": "2.1", "protocol": 2,
                             "features": {"sessions": True, "batch": True, "api_reflect": True,
                                          "logs": True, "lua_timeout": True, "stream": True,
                                          "watch": True, "wait": True},
                             "limits": {"batch_items": 32, "log_events": 2048, "watches": 32},
                             "endpoints": [{"method": "GET", "path": "/logs"}, {"method": "GET", "path": "/stream"},
                                           {"method": "GET", "path": "/watch"}, {"method": "POST", "path": "/watch"},
                                           {"method": "POST", "path": "/unwatch"}, {"method": "POST", "path": "/wait"}]})
        elif u.path == "/stream":
            q = parse_qs(u.query)
            since = int(q.get("since", ["0"])[0])
            wait_ms = int(q.get("wait_ms", ["0"])[0])
            types = q.get("types", [""])[0]
            ev = {"seq": since + 1, "ts": 1, "level": q.get("level", ["info"])[0],
                  "event": (types.split(",")[0] if types else "state"), "msg": "m",
                  "data": {"cur_world": 42}}
            self._send(200, {"ok": True, "next": since + 1, "oldest": 1, "count": 1, "truncated": False,
                             "more": False, "waited_ms": wait_ms, "events": [ev]})
        elif u.path == "/watch":
            self._send(200, {"ok": True, "count": 1, "watches": [
                {"name": "game", "builtin": True, "interval_ms": 500, "timeout_ms": 300, "samples": 3,
                 "changes": 1, "last_ts": 2, "last_change_ts": 2, "last_seq": 4, "ok": True,
                 "data": {"lobby": False, "edit": True, "cur_world": 42}}]})
        elif u.path == "/logs":
            q = parse_qs(u.query)
            since = int(q.get("since", ["0"])[0])
            self._send(200, {"ok": True, "next": since + 1, "oldest": since + 1, "count": 1,
                             "truncated": False,
                             "logs": [{"seq": since + 1, "ts": 1, "level": q.get("level", ["info"])[0],
                                       "event": q.get("event", ["note"])[0], "msg": "m", "detail": "",
                                       "elapsed_ms": -1}]})
        elif u.path == "/api":
            q = parse_qs(u.query)
            self._send(200, {"ok": True, "path": q.get("path", ["_G"])[0], "count": 2,
                             "items": [{"path": "print", "type": "function"},
                                       {"path": "string", "type": "table"}]})
        elif u.path == "/modules":
            self._send(200, {"ok": True, "modules": [{"name": "lua51.dll", "base": "0x1", "size": 10}]})
        elif u.path == "/config":
            self._send(200, {"ok": True, "version": "2.4",
                             "features": dict(self.state.get("features", {})),
                             "persist_file": "native_bridge_features.json",
                             "always_on": ["/health", "/state", "/capabilities"]})
        elif u.path == "/slot_policy":
            self._send(200, {"ok": True, "version": "2.7.6",
                             "allow_unvetted": bool(self.state.get("allow_unvetted", False)),
                             "vetted": [{"class": "MainWorldProxy", "slot": 25, "desc": "getter"},
                                        {"class": "World", "slot": 85, "desc": "block write"},
                                        {"class": "World", "slot": 128, "desc": "state"}],
                             "forbidden_rvas": ["0x1bf5560"]})
        elif u.path == "/rtti":
            q = parse_qs(u.query)
            name = q.get("name", [""])[0]
            if not name:
                self._send(200, {"ok": True, "version": "2.5", "module": "libSandboxGame.dll",
                                 "td_count": 7055, "col_count": 5674, "vtable_count": 5674,
                                 "classes": 5016, "build_ms": 141.0})
            elif name.lower() == "scriptbridge":
                self._send(200, {"ok": True, "version": "2.5", "name": "ScriptBridge",
                                 "qualified": "ScriptBridge", "vtable_count": 1,
                                 "vtables": [{"rva": 60441288, "funcs": 25}],
                                 "module": "libSandboxGame.dll"})
            else:
                self._send(200, {"ok": False, "error": "class_not_found", "name": name, "classes": 5016})
        elif u.path == "/objects":
            q = parse_qs(u.query)
            name = q.get("name", [""])[0]
            if not name:
                self._send(200, {"ok": False, "error": "missing_name",
                                 "hint": "GET /objects?name=ClassName&read=64&max=20"})
            elif name.lower() == "scriptbridge":
                self._send(200, {"ok": True, "version": "2.6", "name": "ScriptBridge",
                                 "qualified": "ScriptBridge", "module_base": "0x180000000",
                                 "vtables": ["0x1a3d42c8"],
                                 "instances": [{"addr": "0x1f2a3b40", "region_type": "private",
                                                "protect": "RW", "hex": "c8423d1a00000000"}],
                                 "instances_found": 1, "truncated": False, "scan_capped": False,
                                 "scanned_mb": 4096, "elapsed_ms": 812.5})
            else:
                self._send(200, {"ok": False, "error": "class_not_found", "name": name})
        elif u.path == "/probe":
            q = parse_qs(u.query)
            addr = q.get("addr", [""])[0]
            if not addr:
                self._send(200, {"ok": False, "error": "missing_addr",
                                 "hint": "GET /probe?addr=0x1A2B3C4D&read=64"})
            elif addr.lower() == "0xdead":
                self._send(200, {"ok": False, "error": "read_failed", "addr": addr, "want": 64})
            else:
                self._send(200, {"ok": True, "version": "2.7", "addr": addr, "read": 16,
                                 "hex": "c8423d1a0000000088423d1a00000000",
                                 "qwords": ["0x1a3d42c8", "0x1a3d4288"],
                                 "module_rva": "0x39a42c8"})
        elif u.path == "/callv":
            q = parse_qs(u.query)
            obj = q.get("obj", [""])[0]
            func = q.get("func", [""])[0]
            name = q.get("name", [""])[0]
            if name:
                if name.lower() != "mainworldproxy":
                    self._send(200, {"ok": False, "error": "class_not_found", "name": name})
                elif int(obj, 16) == 0xDEAD:
                    self._send(200, {"ok": False, "error": "obj_not_readable", "obj": obj})
                elif int(obj, 16) != 0x1F2A3B40:
                    self._send(200, {"ok": False, "error": "not_instance", "name": name})
                else:
                    c = q.get("coord", [""])[0]
                    resp = {"ok": True, "version": "2.7.4", "obj": obj, "name": name,
                            "slot": int(q.get("slot", ["0"])[0]),
                            "ret": hex(int(obj, 16) + 0x10), "elapsed_us": 0.38,
                                 "args": [str(int(q.get(f"arg{i}", ["0"])[0], 0)) for i in range(1, 6)]}
                    if c:
                        resp["coord"] = c
                    resp["query"] = u.query
                    self._send(200, resp)
            elif not obj or not func:
                self._send(200, {"ok": False, "error": "missing_args",
                                 "hint": "GET /callv?obj=0x..&func=0x..[&arg1=&arg2=&arg3=]"})
            elif int(func, 16) < 0x180000000:  # outside fake module image [0x180000000, ...)
                self._send(200, {"ok": False, "error": "func_outside_module", "func": func})
            elif int(obj, 16) == 0xDEAD:
                self._send(200, {"ok": False, "error": "obj_not_readable", "obj": obj})
            else:
                resp = {"ok": True, "version": "2.7.4", "obj": obj, "func": func,
                        "ret": hex(int(obj, 16) + 0x10), "elapsed_us": 0.42,
                            "args": [str(int(q.get(f"arg{i}", ["0"])[0], 0)) for i in range(1, 6)]}
                c = q.get("coord", [""])[0]
                if c:
                    resp["coord"] = c
                resp["query"] = u.query
                self._send(200, resp)
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.headers.get("X-MW-Token") != self.token:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        path = urlparse(self.path).path
        if self._guard(path):
            return
        type(self).seen.append({"path": self.path, **body})
        code = body.get("code", "")
        if path == "/config":
            feats = body.get("features")
            if not isinstance(feats, dict) or not feats:
                self._send(400, {"ok": False, "stage": "request", "error": "missing features object"})
                return
            st = type(self).state
            st.setdefault("features", {})
            for k, v in feats.items():
                if k in nb.KNOWN_FEATURES:
                    st["features"][k] = bool(v)
            st.setdefault("config_posts", []).append(dict(feats))
            self._send(200, {"ok": True, "version": "2.4", "features": dict(st["features"]),
                             "persist_file": "native_bridge_features.json",
                             "always_on": ["/health", "/state", "/capabilities"]})
        elif path == "/block_write":
            items = body.get("items") or []
            self._send(200, {"ok": True, "version": "2.7.5", "obj": body.get("obj"),
                             "name": body.get("name", "World"), "slot": body.get("slot", 85),
                             "done": len(items), "failed": 0, "skipped": 0,
                             "elapsed_us": 12.5, "per_us": 0.5,
                             "items": items})
        elif path == "/log":
            self._send(200, {"ok": True, "seq": 7})
        elif path == "/logs/clear":
            self._send(200, {"ok": True})
        elif path == "/session/reset":
            self._send(200, {"ok": True})
        elif path == "/watch":
            self._send(200, {"ok": True, "name": body.get("name"), "interval_ms": body.get("interval_ms", 500),
                             "timeout_ms": body.get("timeout_ms", 300), "replaced": False})
        elif path == "/unwatch":
            self._send(200, {"ok": True, "removed": 32 if body.get("all") else 1})
        elif path == "/wait":
            c = body.get("code", "")
            if "boom" in c:
                self._send(200, {"ok": False, "stage": "runtime", "error": "boom"})
            elif "never" in c:
                self._send(200, {"ok": True, "satisfied": False, "timeout": True, "waited_ms": 400,
                                 "attempts": 3, "last": {"ok": True, "count": 1, "results": [False]}})
            else:
                self._send(200, {"ok": True, "count": 1, "results": [True], "satisfied": True,
                                 "waited_ms": 12, "attempts": 1})
        elif path == "/batch":
            items = body.get("items") or []
            results = []
            all_ok = True
            for it in items:
                c = it.get("code", "") if isinstance(it, dict) else str(it)
                if "boom" in c:
                    all_ok = False
                    results.append({"ok": False, "stage": "runtime", "error": c, "elapsed_ms": 0})
                else:
                    results.append({"ok": True, "count": 1, "results": [1], "elapsed_ms": 0})
            self._send(200, {"ok": all_ok, "count": len(results), "results": results})
        elif path == "/lua":
            if "boom" in code:
                self._send(200, {"ok": False, "stage": "runtime", "error": "boom"})
            elif 'M.version = "' in code and "M.ops" in code:
                type(self).state["stdlib"] = True
                self._send(200, {"ok": True, "count": 1, "results": [native_ops.stdlib_version()]})
            elif "__MW.dispatch" in code:
                if not type(self).state["stdlib"]:
                    self._send(200, {"ok": True, "count": 1, "results": ["__MW_LIB_MISSING__"]})
                elif "block_get" in code:
                    self._send(200, {"ok": True, "count": 1,
                                     "results": [{"success": True, "x": 1, "y": 60, "z": 2,
                                                  "blockid": 0, "dir": 0, "data": 0}]})
                elif "block_remove" in code:
                    n = code.count('["x"]=')
                    if type(self).state.get("remove_error"):
                        self._send(200, {"ok": True, "count": 1,
                                         "results": [{"success": False, "error": "UGC Block service not found"}]})
                    else:
                        self._send(200, {"ok": True, "count": 1,
                                         "results": [{"success": True, "done": n, "failed": 0,
                                                      "verified": n, "mismatch": 0, "recolored": 0}]})
                elif "place_batch" in code:
                    n = code.count('["x"]=')
                    mis = int(type(self).state.get("place_mismatch") or 0)
                    if type(self).state.get("place_error"):
                        self._send(200, {"ok": True, "count": 1,
                                         "results": [{"success": False, "error": "UGC Block service not found"}]})
                    elif mis:
                        got = [{"x": i, "y": 0, "z": 0, "want": 605, "got": 610} for i in range(min(mis, 8))]
                        self._send(200, {"ok": True, "count": 1,
                                         "results": [{"success": False, "done": n, "failed": 0,
                                                      "verified": n - mis, "mismatch": mis, "recolored": 0,
                                                      "mismatches": got}]})
                    else:
                        self._send(200, {"ok": True, "count": 1,
                                         "results": [{"success": True, "done": n, "failed": 0,
                                                      "verified": n, "mismatch": 0, "recolored": n}]})
                elif "list_maps" in code:
                    self._send(200, {"ok": True, "count": 1,
                                     "results": [{"success": True, "count": 1, "cur_world": 0,
                                                  "maps": [{"index": 0, "worldid": 31024076992189, "name": "ETO_文璃酱的玩法"}]}]})
                elif "enter_map" in code:
                    self._send(200, {"ok": True, "count": 1,
                                     "results": [{"success": True, "accepted": True, "worldid": 31024076992189,
                                                  "cur_world": 0, "method": "WorldArchiveMgr:requestEnterWorld"}]})
                elif "game_state" in code:
                    self._send(200, {"ok": True, "count": 1,
                                     "results": [{"success": True, "state": {"lobby": True, "edit": False, "cur_world": 0}}]})
                else:
                    self._send(200, {"ok": True, "count": 1, "results": [{"success": True, "pong": True}]})
            else:
                self._send(200, {"ok": True, "count": 1, "results": ["hi"]})
        else:
            self._send(404, {"ok": False, "error": "not found"})


@pytest.fixture()
def fake_bridge(tmp_path, monkeypatch):
    # Strict runtime isolation: tests must never fall back to the shared per-user mirror and
    # accidentally drive a real game bridge running on this machine.
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "rt_iso"))
    srv = HTTPServer(("127.0.0.1", 0), _FakeBridge)
    _FakeBridge.seen = []
    _FakeBridge.state.update({"reachable": True, "lua_state": True, "stdlib": True, "features": {},
                              "config_posts": []})
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cfg = {"port": srv.server_address[1], "token": _FakeBridge.token}
    cfg_path = tmp_path / "native_bridge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", cfg_path)
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_portable_bridge.json")
    monkeypatch.setattr(nb, "_portable_helper_info_path", lambda: tmp_path / "no_portable_helper.json")
    # Never probe a real elevated helper from unit tests (auto-inject is covered separately).
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "missing_helper.json")
    nb._STATE_OK_CACHE["cfg"] = None
    nb.reset_auto_state()
    native_ops.reset_stdlib_cache()
    from minworld_mcp import session_cache
    session_cache.invalidate()
    yield srv
    nb._STATE_OK_CACHE["cfg"] = None
    nb.reset_auto_state()
    session_cache.invalidate()
    srv.shutdown()
    srv.server_close()


def test_bridge_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv("MW_RUNTIME_DIR", raising=False)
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


# ---------------------------------------------------------------------------- v2: logs / api / batch / session
def test_capabilities_and_status_expose_features(fake_bridge):
    caps = nb.capabilities()
    assert caps["ok"] and caps["version"] == "2.1" and caps["features"]["logs"] is True
    assert caps["features"]["stream"] is True and caps["features"]["watch"] is True and caps["features"]["wait"] is True
    st = nb.status()
    assert st["ready"] is True and st["capabilities"]["version"] == "2.1"
    assert st["capabilities"]["features"]["batch"] is True


def test_stream_long_poll_params(fake_bridge):
    res = nb.stream(since=4, wait_ms=1500, limit=20, types="state,note", level="warn")
    assert res["ok"] is True and res["waited_ms"] == 1500 and res["events"][0]["seq"] == 5
    assert res["events"][0]["event"] == "state" and res["events"][0]["data"] == {"cur_world": 42}
    # wait_ms is clamped to the bridge limit
    res2 = nb.stream(since=0, wait_ms=999999)
    assert res2["waited_ms"] == 30000


def test_watch_list_add_remove(fake_bridge):
    wl = nb.watch_list()
    assert wl["ok"] is True and wl["watches"][0]["name"] == "game" and wl["watches"][0]["data"]["edit"] is True
    added = nb.watch_add("pos", "return {x=1}", interval_ms=200, timeout_ms=120)
    assert added["ok"] is True and added["name"] == "pos" and added["interval_ms"] == 200
    assert _FakeBridge.seen[-1] == {"path": "/watch", "name": "pos", "code": "return {x=1}",
                                    "interval_ms": 200, "timeout_ms": 120}
    rm = nb.watch_remove("pos")
    assert rm["ok"] is True and rm["removed"] == 1
    rm_all = nb.watch_remove(all_watches=True)
    assert rm_all["ok"] is True and rm_all["removed"] == 32


def test_wait_satisfied_timeout_error_and_empty(fake_bridge):
    ok = nb.wait("return x > 1", timeout_ms=3000)
    assert ok["ok"] is True and ok["satisfied"] is True and ok["attempts"] == 1 and ok["via"] == "native_bridge"
    to = nb.wait("return never_true", timeout_ms=400, interval_ms=80)
    assert to["ok"] is True and to["satisfied"] is False and to["timeout"] is True and to["last"]["results"] == [False]
    err = nb.wait("error('boom')")
    assert err["ok"] is False and err["stage"] == "runtime"
    assert nb.wait("  ")["ok"] is False
    # timeout_ms clamped into the bridge-supported range
    res = nb.wait("return true", timeout_ms=10)
    assert res["ok"] is True and _FakeBridge.seen[-1]["path"] == "/wait" and _FakeBridge.seen[-1]["timeout_ms"] == 100


def test_stdlib_map_ops_dispatch(fake_bridge):
    native_ops.ensure_stdlib()
    maps = native_ops.dispatch("list_maps", {"filter": ""})
    assert maps["ok"] is True and maps["maps"][0]["name"] == "ETO_文璃酱的玩法" and maps["cur_world"] == 0
    ent = native_ops.dispatch("enter_map", {"worldid": 31024076992189, "confirm": True})
    assert ent["ok"] is True and ent["method"] == "WorldArchiveMgr:requestEnterWorld"
    st = native_ops.dispatch("game_state", {})
    assert st["ok"] is True and st["state"]["lobby"] is True


def test_logs_cursor_and_filters(fake_bridge):
    lg = nb.logs(since=4, limit=10, level="warn", event="note")
    assert lg["ok"] and lg["next"] == 5 and lg["logs"][0]["seq"] == 5


def test_api_reflect(fake_bridge):
    r = nb.api(path="string", prefix="string.", depth=2, limit=50)
    assert r["ok"] and r["path"] == "string" and r["count"] == 2
    assert nb.api(path="_G")["items"][0]["path"] == "print"


def test_batch_and_session_reset_and_log_event(fake_bridge):
    b = nb.batch(["return 1", {"code": "error('boom')", "label": "bad"}, "return 2"], session="repl")
    assert b["ok"] is False and b["count"] == 3 and b["results"][1]["ok"] is False
    assert b["results"][2]["results"] == [1] and b["via"] == "native_bridge"
    assert nb.reset_session(session="repl")["ok"] is True
    assert nb.reset_session(all_sessions=True)["ok"] is True
    assert nb.log_event("marker", level="warn", event="note", detail="d")["ok"] is True
    assert nb.clear_logs()["ok"] is True
    lr = nb.lua("return 1", session="repl")
    assert lr["ok"] is True and lr["via"] == "native_bridge"


def test_ensure_injected_uses_bridge_captured_state(fake_bridge):
    res = nb.ensure_injected()
    assert res["ok"] is True and res["lua_state"] is True and res["injected_now"] is False


# ---------------------------------------------------------------------------- native_ops / stdlib
def test_lua_literal_encoding():
    assert native_ops._lua_literal({"a": 1, "b": [True, None, "x"]}) == '{["a"]=1,["b"]={true,nil,"x"}}'
    assert native_ops._lua_literal('he"llo\n') == '"he\\"llo\\n"'
    assert native_ops._lua_literal({1: "x"}) == '{[1]="x"}'


def test_ensure_stdlib_deploys_once_and_recovers(fake_bridge):
    r1 = native_ops.ensure_stdlib()
    assert r1["ok"] and r1["deployed"] is True and r1["version"] == native_ops.stdlib_version()
    r2 = native_ops.ensure_stdlib()
    assert r2["ok"] and r2["deployed"] is False and r2["cached"] is True
    # session lost (e.g. map reload) -> guard returns MISSING_MARK -> automatic redeploy + retry
    _FakeBridge.state["stdlib"] = False
    out = native_ops.dispatch("ping", {})
    assert out["ok"] is True and out["via"] == "native_bridge"
    assert _FakeBridge.state["stdlib"] is True


def test_dispatch_unavailable_raises(fake_bridge, monkeypatch):
    monkeypatch.setattr(nb, "health", lambda timeout=1.0: {"reachable": False, "error": "down"})
    with pytest.raises(native_ops.NativeBridgeUnavailable):
        native_ops.dispatch("ping", {})
    monkeypatch.setattr(nb, "health", lambda timeout=1.0: {"reachable": True, "lua_state": False})
    assert native_ops.available() is False
    with pytest.raises(native_ops.NativeBridgeUnavailable):
        native_ops.dispatch("ping", {})


def test_place_blocks_chunks_and_job_status(fake_bridge):
    native_ops.ensure_stdlib()
    _FakeBridge.seen.clear()
    blocks = [{"x": i, "y": 0, "z": 0} for i in range(45)]
    res = native_ops.place_blocks(blocks=blocks, batch_per_tick=20)
    assert res["ok"] is True and res["total"] == 45 and res["done"] == 45 and res["failed"] == 0
    place_calls = [s for s in _FakeBridge.seen if s.get("path") == "/lua" and "place_batch" in s.get("code", "")]
    assert len(place_calls) == 3  # 20 + 20 + 5
    st = native_ops.job_status(res["job_id"])
    assert st["ok"] and st["found"] is True and st["finished"] is True and st["done"] == 45
    assert native_ops.job_status("nope")["found"] is False


def test_block_get_remove_and_verified_place(fake_bridge):
    native_ops.ensure_stdlib()
    g = native_ops.block_get(1, 60, 2)
    assert g["ok"] is True and g["blockid"] == 0 and g["dir"] == 0 and g["via"] == "native_bridge"
    rm = native_ops.block_remove(blocks=[{"x": 1, "y": 60, "z": 2}, {"x": 2, "y": 60, "z": 2}])
    assert rm["ok"] and rm["done"] == 2 and rm["verified"] == 2 and rm["mismatch"] == 0
    assert native_ops.block_remove(blocks=[])["ok"] is False
    res = native_ops.place_blocks(blocks=[{"x": 1, "y": 60, "z": 2}], mode="replace", verify=True)
    assert res["ok"] and res["verified"] == 1 and res["mismatch"] == 0


def test_place_mismatch_is_not_counted_as_op_failure(fake_bridge):
    native_ops.ensure_stdlib()
    try:
        _FakeBridge.state["place_mismatch"] = 2
        res = native_ops.place_blocks(blocks=[{"x": i, "y": 0, "z": 0} for i in range(4)], verify=True)
        assert res["ok"] is False and res["success"] is False
        assert res["done"] == 4 and res["failed"] == 0
        assert res["verified"] == 2 and res["mismatch"] == 2
        assert res["mismatches"] and res["mismatches"][0]["got"] == 610
        _FakeBridge.state.pop("place_mismatch", None)

        _FakeBridge.state["place_error"] = True
        err = native_ops.place_blocks(blocks=[{"x": 0, "y": 0, "z": 0}])
        assert err["ok"] is False and err["failed"] == 1 and err["done"] == 0
        assert "Block service" in (err["first_error"] or "")
        _FakeBridge.state.pop("place_error", None)

        _FakeBridge.state["remove_error"] = True
        rerr = native_ops.block_remove(blocks=[{"x": 0, "y": 0, "z": 0}])
        assert rerr["ok"] is False and rerr["failed"] == 1
        assert "Block service" in (rerr["first_error"] or "")
        _FakeBridge.state.pop("remove_error", None)
    finally:
        for k in ("place_mismatch", "place_error", "remove_error"):
            _FakeBridge.state.pop(k, None)


def test_native_ops_missing_bridge_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "none.json")
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "none_helper.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "none_shared.json")
    monkeypatch.setattr(nb, "_portable_helper_info_path", lambda: tmp_path / "none_shared_helper.json")
    nb._STATE_OK_CACHE["cfg"] = None
    nb.reset_auto_state()
    try:
        assert native_ops.available() is False
        with pytest.raises(native_ops.NativeBridgeUnavailable):
            native_ops.ensure_stdlib()
    finally:
        nb._STATE_OK_CACHE["cfg"] = None
        nb.reset_auto_state()


# ---------------------------------------------------------------------------- auto-injection
def _http_down(*_a, **_k):
    raise nb.NativeBridgeError("BRIDGE_UNREACHABLE", "down")


def test_auto_inject_already_online(fake_bridge):
    a = nb.auto_inject(reason="test")
    assert a["ok"] is True and a["already"] is True and a["lua_state"] is True
    assert nb.status()["auto"]["enabled"] is True
    assert nb.status()["auto"]["watcher"] is False


def test_auto_inject_skips_without_helper_then_throttles(tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "_http", _http_down)
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "missing_helper.json")
    nb.reset_auto_state()
    a1 = nb.auto_inject(reason="test")
    assert a1["ok"] is False and a1["skipped"] == "helper_not_running"
    assert "start_native_bridge_admin" in a1["hint"]
    # Second call is throttled (helper backoff) -> fast path, no new attempt.
    st = nb.auto_status()
    a2 = nb.auto_inject(reason="test")
    assert a2["ok"] is False and a2["skipped"] == "cooldown" and a2["retry_in_s"] > 0
    assert nb.auto_status()["attempts"] == st["attempts"]
    # force=True ignores the throttle
    a3 = nb.auto_inject(reason="test", force=True)
    assert a3["skipped"] == "helper_not_running"
    assert nb.auto_status()["attempts"] == st["attempts"] + 1
    nb.reset_auto_state()


def test_auto_inject_calls_helper_when_alive(monkeypatch, tmp_path):
    monkeypatch.setattr(nb, "_http", _http_down)
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "missing_helper.json")
    nb.reset_auto_state()
    calls = []
    monkeypatch.setattr(nb, "helper_status", lambda: {"running": True, "pid": 7})
    monkeypatch.setattr(nb, "ensure_injected",
                        lambda pid=None, trigger_state=True, wait_s=8.0: (
                            calls.append({"pid": pid, "trigger_state": trigger_state, "wait_s": wait_s}),
                            {"ok": True, "injected_now": True, "lua_state": True, "pid": 321, "port": 7801})[1])
    a = nb.auto_inject(reason="unit")
    assert a["ok"] is True and a["already"] is False and a["injected_now"] is True and a["pid"] == 321
    # auto path never asks for the 7800 trigger fallback
    assert calls == [{"pid": None, "trigger_state": False, "wait_s": 7.0}]
    st = nb.auto_status()
    assert st["attempts"] == 1 and st["injected"] == 1 and st["last_ok"] is True and st["last_reason"] == "unit"
    nb.reset_auto_state()


def test_auto_inject_failure_cooldown(monkeypatch, tmp_path):
    monkeypatch.setattr(nb, "_http", _http_down)
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "missing_helper.json")
    nb.reset_auto_state()
    monkeypatch.setattr(nb, "helper_status", lambda: {"running": True, "pid": 7})
    monkeypatch.setattr(nb, "ensure_injected", lambda **k: {
        "ok": False, "error": {"code": "INJECT_FAILED", "message": "GAME_NOT_FOUND"}})
    a1 = nb.auto_inject(reason="unit")
    assert a1["ok"] is False and "GAME_NOT_FOUND" in a1["error"]
    a2 = nb.auto_inject(reason="unit")
    assert a2["skipped"] == "cooldown"
    nb.reset_auto_state()


def test_try_lua_auto_injects_before_fallback(monkeypatch):
    monkeypatch.setattr(nb, "_http", _http_down)
    seen = []
    monkeypatch.setattr(nb, "auto_inject", lambda **kw: (seen.append(kw), {"ok": False, "skipped": "x"})[1])
    assert nb.try_lua("return 1") is None
    assert seen and seen[0]["reason"] == "mw_lua_run"


def test_native_ops_dispatch_auto_injects(monkeypatch):
    states = [{"reachable": False, "error": "down"}, {"reachable": True, "lua_state": True}]
    calls = []

    def fake_health(timeout=1.0):
        return states[min(len(calls), len(states) - 1)]

    monkeypatch.setattr(nb, "health", fake_health)
    monkeypatch.setattr(nb, "auto_inject", lambda **kw: (calls.append(kw), {"ok": True})[1])
    h = native_ops._require_lua_state()
    assert h["lua_state"] is True and len(calls) == 1 and calls[0]["reason"] == "native_ops"


def test_start_auto_watch_respects_disable(monkeypatch):
    monkeypatch.setenv("MW_AUTO_INJECT", "0")
    assert nb.auto_enabled() is False
    assert nb.start_auto_watch() is False
    monkeypatch.delenv("MW_AUTO_INJECT", raising=False)
    assert nb.auto_enabled() is True


def test_native_op_has_no_dead_file_bridge_fallback(monkeypatch):
    from minworld_mcp import server

    assert not hasattr(server, "_call_bridge") and not hasattr(server, "_native_or_bridge")
    monkeypatch.setattr(native_ops, "dispatch", lambda *a, **kw: (_ for _ in ()).throw(native_ops.NativeBridgeUnavailable("bridge down")))
    for action in ("ping", "player_pos", "teleport", "spawn_prefab", "notify", "set_model", "item_add_part"):
        res = server._native_op("mw_ping", action, {})
        d = res.structuredContent or {}
        assert d.get("offline") is True
        assert d.get("error", {}).get("code") == "NATIVE_BRIDGE_UNAVAILABLE"
        assert "mw_bridge_get_script" not in str(d)


def test_server_mw_ping_and_lua_run_timeout_wiring(monkeypatch):
    from minworld_mcp import server
    seen = []
    monkeypatch.setattr(server, "_native_op", lambda name, action, params=None, timeout_ms=5000: (
        seen.append((name, action, timeout_ms)), "ok")[1])
    assert server.mw_ping() == "ok"
    assert seen == [("mw_ping", "ping", 10000)]

    lua_calls = []
    monkeypatch.setattr(nb, "try_lua", lambda code, timeout_ms=5000, detail=None: (
        lua_calls.append((code, timeout_ms, detail)), {"ok": True, "results": [1], "via": "native_bridge"})[1])
    r = server.mw_lua_run("return 1", confirm=True, timeout_ms=4321)
    assert lua_calls == [("return 1", 4321, None)]
    assert r.structuredContent["via"] == "native_bridge"
    r2 = server.mw_lua_run("return 2", confirm=True, detail="full")
    assert lua_calls[-1] == ("return 2", 5000, "full")


def test_portable_mirror_isolation_and_pid_access_denied(tmp_path, monkeypatch):
    import ctypes
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "iso" / "native_bridge.json")
    shared = tmp_path / "shared" / "native_bridge.json"
    shared.parent.mkdir()
    shared.write_text(json.dumps({"port": 9999, "token": "other"}), encoding="utf-8")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: shared)
    assert nb._bridge_configs() == []

    # Explicit MW_RUNTIME_DIR also prevents ensure_bridge_config / _write_info from touching portable mirrors.
    monkeypatch.setattr(nh, "BRIDGE_CONFIG_PATH", tmp_path / "iso" / "native_bridge.json")
    monkeypatch.setattr(nh, "HELPER_INFO_PATH", tmp_path / "iso" / "native_helper.json")
    monkeypatch.setattr(nh, "portable_bridge_config_path", lambda: tmp_path / "shared" / "nh_bridge.json")
    monkeypatch.setattr(nh, "portable_helper_info_path", lambda: tmp_path / "shared" / "nh_helper.json")
    nh.ensure_bridge_config()
    assert not (tmp_path / "shared" / "nh_bridge.json").exists()
    nh._write_info({"pid": 123, "port": 1, "token": "t"})
    assert not (tmp_path / "shared" / "nh_helper.json").exists()

    # OpenProcess failing with ERROR_ACCESS_DENIED (5) means the elevated process IS alive.
    monkeypatch.setattr(nh.kernel32, "OpenProcess", lambda *a, **k: None)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)
    assert nh._pid_alive(4321) is True
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87)
    assert nh._pid_alive(4321) is False


def test_place_and_remove_box_truncation_flags(monkeypatch):
    monkeypatch.setattr(native_ops, "MAX_BLOCKS", 10)
    monkeypatch.setattr(native_ops, "_require_lua_state", lambda: {})
    monkeypatch.setattr(native_ops, "dispatch", lambda op, p, timeout_ms=5000: {
        "success": True, "done": len(p.get("blocks", [])), "failed": 0, "verified": len(p.get("blocks", [])),
        "mismatch": 0, "recolored": 0,
    })
    box = {"x1": 1, "y1": 1, "z1": 1, "x2": 5, "y2": 5, "z2": 5}  # 5^3 = 125 cells
    pr = native_ops.place_blocks(box=box, batch_per_tick=20)
    assert pr["ok"] and pr["total"] == 10 and pr["requested_total"] == 125 and pr["truncated"] is True
    rm = native_ops.block_remove(box=box)
    assert rm["ok"] and rm["total"] == 10 and rm["requested_total"] == 125 and rm["truncated"] is True
    pr2 = native_ops.place_blocks(box={"x1": 1, "y1": 1, "z1": 1, "x2": 2, "y2": 2, "z2": 2})
    assert pr2["requested_total"] == 8 and pr2["truncated"] is False


def test_feature_switches_get_set_and_guard(fake_bridge):
    # GET /config: live map + always-on diagnostics
    cfg = nb.bridge_config()
    assert cfg["ok"] is True and "features" in cfg and cfg.get("always_on") == ["/health", "/state", "/capabilities"]
    # disable the lua group -> /lua is guarded with feature_disabled (HTTP 403)
    res = nb.bridge_config_set({"lua": False})
    assert res["ok"] is True and res["features"]["lua"] is False
    out = nb.lua("return 1")
    assert out["ok"] is False and "feature_disabled" in str(out.get("error")) and out["stage"] == "transport"
    # other groups are unaffected (health stays reachable, /config itself works)
    assert nb.health()["reachable"] is True
    assert nb.bridge_config()["features"]["lua"] is False
    # re-enable -> lua works again
    res2 = nb.bridge_config_set({"lua": True})
    assert res2["features"]["lua"] is True
    assert nb.lua("return 1")["ok"] is True
    # unknown feature name is rejected client-side without touching the bridge
    with pytest.raises(nb.NativeBridgeError) as ei:
        nb.bridge_config_set({"nope": False})
    assert ei.value.code == "BAD_REQUEST"
    assert _FakeBridge.state["config_posts"][-1] == {"lua": True}  # invalid call never posted


def test_lua_detail_param_passthrough(fake_bridge):
    nb.lua("return 1", detail="full")
    assert _FakeBridge.seen[-1].get("detail") == "full"
    nb.lua("return 1")
    assert "detail" not in _FakeBridge.seen[-1]


def test_mw_lua_run_fallback_disabled_env(fake_bridge, monkeypatch):
    import os
    from minworld_mcp import server
    monkeypatch.setenv("MW_7800_FALLBACK", "0")
    assert server._allow_7800_fallback() is False
    # bridge rejects /lua (feature off) -> no 7800 fallback, structured native-unavailable error
    nb.bridge_config_set({"lua": False})
    r = server.mw_lua_run("return 1", confirm=True)
    data = r.structuredContent
    assert data["ok"] is False and data["error"]["code"] == "NATIVE_BRIDGE_UNAVAILABLE"
    assert data["error"]["retryable"] is True
    monkeypatch.setenv("MW_7800_FALLBACK", "1")
    assert server._allow_7800_fallback() is True


def test_mw_native_config_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "cfg_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_config(action="get")
    data = r.structuredContent
    assert data["ok"] is False and data["offline"] is True
    assert data["error"]["code"] == "NO_BRIDGE_CONFIG" and data["error"]["retryable"] is True
    nb._STATE_OK_CACHE["cfg"] = None


def test_feature_switches_get_set_and_guard(fake_bridge):
    # GET /config: live map + always-on diagnostics
    cfg = nb.bridge_config()
    assert cfg["ok"] is True and "features" in cfg and cfg.get("always_on") == ["/health", "/state", "/capabilities"]
    # disable the lua group -> /lua is guarded with feature_disabled (HTTP 403)
    res = nb.bridge_config_set({"lua": False})
    assert res["ok"] is True and res["features"]["lua"] is False
    out = nb.lua("return 1")
    assert out["ok"] is False and "feature_disabled" in str(out.get("error")) and out["stage"] == "transport"
    # other groups are unaffected (health stays reachable, /config itself works)
    assert nb.health()["reachable"] is True
    assert nb.bridge_config()["features"]["lua"] is False
    # re-enable -> lua works again
    res2 = nb.bridge_config_set({"lua": True})
    assert res2["features"]["lua"] is True
    assert nb.lua("return 1")["ok"] is True
    # unknown feature name is rejected client-side without touching the bridge
    with pytest.raises(nb.NativeBridgeError) as ei:
        nb.bridge_config_set({"nope": False})
    assert ei.value.code == "BAD_REQUEST"
    assert _FakeBridge.state["config_posts"][-1] == {"lua": True}  # invalid call never posted


def test_lua_detail_param_passthrough(fake_bridge):
    nb.lua("return 1", detail="full")
    assert _FakeBridge.seen[-1].get("detail") == "full"
    nb.lua("return 1")
    assert "detail" not in _FakeBridge.seen[-1]


def test_mw_lua_run_fallback_disabled_env(fake_bridge, monkeypatch):
    import os
    from minworld_mcp import server
    monkeypatch.setenv("MW_7800_FALLBACK", "0")
    assert server._allow_7800_fallback() is False
    # bridge rejects /lua (feature off) -> no 7800 fallback, structured native-unavailable error
    nb.bridge_config_set({"lua": False})
    r = server.mw_lua_run("return 1", confirm=True)
    data = r.structuredContent
    assert data["ok"] is False and data["error"]["code"] == "NATIVE_BRIDGE_UNAVAILABLE"
    assert data["error"]["retryable"] is True
    monkeypatch.setenv("MW_7800_FALLBACK", "1")
    assert server._allow_7800_fallback() is True


def test_mw_native_config_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "cfg_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_config(action="get")
    data = r.structuredContent
    assert data["ok"] is False and data["offline"] is True
    assert data["error"]["code"] == "NO_BRIDGE_CONFIG" and data["error"]["retryable"] is True
    nb._STATE_OK_CACHE["cfg"] = None


def test_rtti_query_summary_and_class(fake_bridge):
    # summary
    s = nb.rtti()
    assert s["ok"] is True and s["classes"] == 5016 and s["vtable_count"] == 5674
    assert s["via"] == "native_bridge"
    # class detail
    c = nb.rtti(name="ScriptBridge")
    assert c["ok"] is True and c["qualified"] == "ScriptBridge"
    assert c["vtables"] == [{"rva": 60441288, "funcs": 25}]
    # unknown class -> structured error, not exception
    u = nb.rtti(name="NoSuchClass")
    assert u["ok"] is False and u["error"] == "class_not_found"
    # feature guard: disable rtti -> 403 transport error
    nb.bridge_config_set({"rtti": False})
    g = nb.rtti()
    assert g["ok"] is False and g["stage"] == "transport" and "feature_disabled" in str(g["error"])
    nb.bridge_config_set({"rtti": True})


def test_mw_native_rtti_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "rtti_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_rtti(name="ScriptBridge")
    data = r.structuredContent
    assert data["ok"] is False and data["code"] == "NO_BRIDGE_CONFIG"
    assert "native_bridge.json" in data["error"]
    nb._STATE_OK_CACHE["cfg"] = None


def test_objects_query_and_guards(fake_bridge):
    # instance scan (fake data)
    r = nb.objects("ScriptBridge", read_bytes=16, max_results=5)
    assert r["ok"] is True and r["name"] == "ScriptBridge"
    assert r["instances_found"] == 1
    inst = r["instances"][0]
    assert inst["addr"].startswith("0x") and inst["region_type"] == "private" and inst["protect"] == "RW"
    assert "hex" in inst
    # params are forwarded
    assert r["via"] == "native_bridge"
    # missing name -> structured error
    m = nb.objects("")
    assert m["ok"] is False and m["error"] == "missing_name"
    # unknown class -> structured error
    u = nb.objects("NoSuchClass")
    assert u["ok"] is False and u["error"] == "class_not_found"
    # feature guard: disable objects -> 403 transport error
    nb.bridge_config_set({"objects": False})
    g = nb.objects("ScriptBridge")
    assert g["ok"] is False and g["stage"] == "transport" and "feature_disabled" in str(g["error"])
    nb.bridge_config_set({"objects": True})


def test_mw_native_objects_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "obj_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_objects(name="ScriptBridge")
    data = r.structuredContent
    assert data["ok"] is False and data["code"] == "NO_BRIDGE_CONFIG"
    assert "native_bridge.json" in data["error"]
    nb._STATE_OK_CACHE["cfg"] = None


def test_probe_query_and_guards(fake_bridge):
    # normal read: hex + qwords + module_rva
    r = nb.probe("0x1f2a3b40", read=16)
    assert r["ok"] is True and r["addr"] == "0x1f2a3b40"
    assert r["hex"] == "c8423d1a0000000088423d1a00000000"
    assert r["qwords"] == ["0x1a3d42c8", "0x1a3d4288"]
    assert r["module_rva"] == "0x39a42c8"
    # missing addr -> structured error
    m = nb.probe("")
    assert m["ok"] is False and m["error"] == "missing_addr"
    # unmapped page -> structured read_failed (crash-safe)
    u = nb.probe("0xdead")
    assert u["ok"] is False and u["error"] == "read_failed"
    # feature guard: disable probe -> 403 transport error
    nb.bridge_config_set({"probe": False})
    g = nb.probe("0x1f2a3b40")
    assert g["ok"] is False and g["stage"] == "transport" and "feature_disabled" in str(g["error"])
    nb.bridge_config_set({"probe": True})


def test_mw_native_probe_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "probe_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_probe(addr="0x1234")
    data = r.structuredContent
    assert data["ok"] is False and data["code"] == "NO_BRIDGE_CONFIG"
    nb._STATE_OK_CACHE["cfg"] = None


def test_callv_query_and_guards(fake_bridge):
    # normal call (fake returns ret)
    r = nb.callv("0x1f2a3b40", "0x1801b06dd0")
    assert r["ok"] is True and int(r["ret"], 16) == 0x1f2a3b50
    assert "elapsed_us" in r
    # missing args -> structured error
    m = nb.callv("", "0x1")
    assert m["ok"] is False and m["error"] == "missing_args"
    # func outside module -> structured error
    o = nb.callv("0x1f2a3b40", "0xdeadbeef")
    assert o["ok"] is False and o["error"] == "func_outside_module"
    # obj not readable -> structured error
    u = nb.callv("0xdead", "0x1801b06dd0")
    assert u["ok"] is False and u["error"] == "obj_not_readable"
    # feature guard: disable callv -> 403 transport error
    nb.bridge_config_set({"callv": False})
    g = nb.callv("0x1f2a3b40", "0x1801b06dd0")
    assert g["ok"] is False and g["stage"] == "transport" and "feature_disabled" in str(g["error"])
    nb.bridge_config_set({"callv": True})


def test_mw_native_callv_tool_offline(tmp_path, monkeypatch):
    from minworld_mcp import server
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "callv_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "no_mirror.json")
    nb._STATE_OK_CACHE["cfg"] = None
    r = server.mw_native_callv(obj="0x1", func="0x2")
    data = r.structuredContent
    assert data["ok"] is False and data["code"] == "NO_BRIDGE_CONFIG"
    nb._STATE_OK_CACHE["cfg"] = None


def test_callv_slot_mode(fake_bridge):
    # slot mode: resolved + instance guard
    r = nb.callv_slot("0x1f2a3b40", "MainWorldProxy", 25)
    assert r["ok"] is True and int(r["ret"], 16) == 0x1f2a3b50 and r["slot"] == 25
    # unknown class
    u = nb.callv_slot("0x1f2a3b40", "NoSuch", 0)
    assert u["ok"] is False and u["error"] == "class_not_found"
    # wrong instance -> not_instance guard
    w = nb.callv_slot("0x1f2a3b41", "MainWorldProxy", 25)
    assert w["ok"] is False and w["error"] == "not_instance"


def test_callv_stack_args_forwarded(fake_bridge):
    """v2.7.3: arg4/arg5 reach the bridge query (stack params for 5-arg engine fns)."""
    r = nb.callv("0x1f2a3b40", "0x1801b06dd0", 1, 2, 3, 4, 5)
    assert r["ok"] and r["version"] == "2.7.4"
    assert r["args"] == ["1", "2", "3", "4", "5"]
    r2 = nb.callv_slot("0x1f2a3b40", "MainWorldProxy", 25, 7, 8, 9, 10, 11)
    assert r2["ok"]


def test_callv_coord_forwarded(fake_bridge):
    """v2.7.4: coord=X,Y,Z (or 3-tuple) reaches /callv for World slot 85 stack WCoord."""
    r = nb.callv_slot("0x1f2a3b40", "MainWorldProxy", 85, 0, 605, 0, 3, coord="8,60,8")
    assert r["ok"] and r["coord"] == "8,60,8"
    assert "coord=8%2C60%2C8" in r["query"]
    assert "arg4=0x3" in r["query"]
    r2 = nb.callv("0x1f2a3b40", "0x1801b06dd0", 0, 605, 0, 3, coord=(10, 60, 8))
    assert r2["ok"] and r2["coord"] == "10,60,8"
    # Python ints are serialized as hex because the bridge parses arg* base-16
    assert "arg2=0x25d" in r2["query"]
    # MCP tool exposes arg4/arg5/coord too
    from minworld_mcp import server
    res = server.mw_native_callv_slot(obj="0x1f2a3b40", name="MainWorldProxy",
                                      slot=85, arg2=605, arg4=3, coord="8,60,8")
    assert res.structuredContent["ok"] is True and res.structuredContent["coord"] == "8,60,8"


def test_block_write_batch_forwarded(fake_bridge):
    """v2.7.5: /block_write forwards object and compact-array items in one POST."""
    items = [{"x": 10, "y": 60, "z": 8, "blockid": 605, "state": 0}, [11, 60, 8, 605, 0]]
    r = nb.block_write("0xe45d4870", items=items)
    assert r["ok"] and r["version"] == "2.7.5" and r["done"] == 2
    assert r["items"] == items
    assert "block_write" in nb.KNOWN_FEATURES
    from minworld_mcp import server
    no = server.mw_native_block_write(obj="0xe45d4870", items=items)
    assert no.structuredContent["ok"] is False
    yes = server.mw_native_block_write(obj="0xe45d4870", items=items, confirm=True)
    assert yes.structuredContent["ok"] is True and yes.structuredContent["done"] == 2


def test_slot_policy_healthcheck(fake_bridge):
    """v2.7.6: knowledge base vs live bridge policy and World vtable slot self-check."""
    from minworld_mcp import slot_policy, server
    pol = nb.slot_policy()
    assert pol["ok"] and pol["version"] == "2.7.6" and "0x1bf5560" in pol["forbidden_rvas"]
    rtti = {"ok": True, "vtables": [{"rva": 56152968, "funcs": 130}, {"rva": 56154016, "funcs": 20}]}
    ok = slot_policy.check(pol, rtti)
    assert ok["ok"] is True and "World:85" in ok["kb_vetted"]
    # version drift (World vtable shrunk) -> self-heal guidance
    drift = slot_policy.check(pol, {"ok": True, "vtables": [{"funcs": 100}]})
    assert drift["ok"] is False and any("版本重排" in i for i in drift["issues"])
    assert drift["self_heal"]
    # unvetted opt-in -> risk warning
    risky = slot_policy.check({"ok": True, "version": "2.7.6", "allow_unvetted": True,
                               "vetted": pol["vetted"], "forbidden_rvas": pol["forbidden_rvas"]}, rtti)
    assert risky["ok"] is False and any("callv_unvetted" in i for i in risky["issues"])
    assert "callv_unvetted" in nb.KNOWN_FEATURES
    tool = server.mw_native_slot_policy()
    assert "kb_vetted" in tool.structuredContent
