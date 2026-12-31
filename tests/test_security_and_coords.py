"""Unit tests for DPI-aware client coordinate geometry, config whitelist, and HTTP auth guard."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from minworld_mcp import config as cfg_mod
from minworld_mcp import server as server_mod
from minworld_mcp import winops


def test_config_whitelist_and_ranges(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", tmp_path / "config.json")
    cfg = cfg_mod.update_config({"poll_interval": 0.2, "batch_per_tick": 200})
    assert cfg["poll_interval"] == 0.2
    with pytest.raises(ValueError):
        cfg_mod.update_config({"evil_key": 1})
    with pytest.raises(ValueError):
        cfg_mod.update_config({"poll_interval": 0.0001})
    with pytest.raises(ValueError):
        cfg_mod.update_config({"batch_per_tick": "not_an_int"})
    cfg2 = cfg_mod.update_config({"official_owid": 31024076992189})
    assert cfg2["official_owid"] == 31024076992189
    with pytest.raises(ValueError):
        cfg_mod.update_config({"official_owid": "abc"})
    with pytest.raises(ValueError):
        cfg_mod.update_config({"official_owid": 0})


def test_env_overrides_config_file(tmp_path: Path, monkeypatch):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"game_install_dir": "D:/from_json/game", "poll_interval": 0.5}), encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", p)
    monkeypatch.setenv("MW_GAME_INSTALL_DIR", str(tmp_path / "from_env"))
    cfg = cfg_mod.get_config()
    assert Path(cfg["game_install_dir"]) == tmp_path / "from_env"
    assert cfg["poll_interval"] == 0.5


def test_win32_client_geometry_consistency():
    assert winops.DPI_AWARE is True
    wins = winops.list_windows()
    # 找一个非最小化的可见窗口验证 client_px -> screen_px -> client_px 往返一致性
    hwnd = None
    for w in wins:
        try:
            g = winops.get_client_geometry(w["hwnd"])
            if not g["iconic"] and g["client_size"][0] > 200 and g["client_size"][1] > 200:
                hwnd = w["hwnd"]
                break
        except Exception:
            continue
    if hwnd is None:
        pytest.skip("当前桌面没有非最小化的可见窗口可供几何校验")
    sx, sy = winops._to_screen_xy(hwnd, 0.5, 0.5, True, space="client_px")
    geo = winops.get_client_geometry(hwnd)
    ox, oy = geo["client_origin_screen"]
    cw, ch = geo["client_size"]
    assert abs(sx - (ox + cw // 2)) <= 1
    assert abs(sy - (oy + ch // 2)) <= 1


def test_http_non_loopback_requires_token():
    with pytest.raises(ValueError):
        server_mod.main(transport="streamable-http", host="0.0.0.0", port=19999)


def test_http_security_middleware_guard():
    called = []

    async def dummy_app(scope, receive, send):
        called.append(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def run_req(headers: dict[str, str]):
        statuses = []
        scope = {
            "type": "http", "method": "POST", "path": "/mcp",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                statuses.append(msg["status"])

        guard = server_mod._HttpSecurityGuard(dummy_app, token="secret123", allowed_hosts={"127.0.0.1:8765"})
        await guard(scope, receive, send)
        return statuses[0]

    assert asyncio.run(run_req({"host": "127.0.0.1:8765"})) == 401
    assert asyncio.run(run_req({"host": "evil.example.com", "authorization": "Bearer secret123"})) == 403
    assert asyncio.run(run_req({"host": "127.0.0.1:8765", "authorization": "Bearer secret123"})) == 200
    assert len(called) == 1
