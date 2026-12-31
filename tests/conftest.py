"""Global test isolation: unit tests must never touch the real game bridge or elevated helper.

Even when tests only patch ``BRIDGE_CONFIG_PATH`` / ``_http``, the cross-runtime portable mirror
(``%LOCALAPPDATA%\\MiniWorldMCP``) would otherwise be consulted as a fallback. Pin MW_RUNTIME_DIR
and redirect all bridge/helper info paths to nonexistent per-test locations by default; tests that
explicitly exercise a fake bridge or portable mirror override these with their own monkeypatch.
"""
from __future__ import annotations

import pytest

from minworld_mcp import native_bridge as nb, native_helper as nh, native_ops


@pytest.fixture(autouse=True)
def _isolate_native_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("MW_RUNTIME_DIR", str(tmp_path / "mw_runtime_iso"))
    monkeypatch.setattr(nb, "BRIDGE_CONFIG_PATH", tmp_path / "absent_bridge.json")
    monkeypatch.setattr(nb, "HELPER_INFO_PATH", tmp_path / "absent_helper.json")
    monkeypatch.setattr(nb, "_portable_bridge_config_path", lambda: tmp_path / "absent_shared_bridge.json")
    monkeypatch.setattr(nb, "_portable_helper_info_path", lambda: tmp_path / "absent_shared_helper.json")
    nb._STATE_OK_CACHE["cfg"] = None
    nb.reset_auto_state()
    native_ops.reset_stdlib_cache()
    yield
    nb._STATE_OK_CACHE["cfg"] = None
    nb.reset_auto_state()
    native_ops.reset_stdlib_cache()
