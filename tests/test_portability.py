"""Portability guards: bundled resources, no machine-specific paths, portable launchers."""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

from minworld_mcp import config, launchers, native_helper as nh, native_ops, script_bootstrap as sb

REPO = Path(__file__).resolve().parent.parent


def test_resources_are_inside_package():
    pkg = Path(config.__file__).resolve().parent
    for path in (config.LUA_TEMPLATE_PATH, config.PROFILE_PATH, sb.DEFAULT_RECIPE_PATH, nh.DLL_PATH,
                 native_ops.STDLIB_PATH):
        assert path.exists(), f"missing bundled resource: {path}"
        assert pkg in path.resolve().parents, f"resource must live inside the package: {path}"
    assert nh.DLL_PATH.suffix.lower() == ".dll"
    assert native_ops.STDLIB_PATH.suffix.lower() == ".lua"
    assert native_ops.stdlib_version() == "1.0"
    src = native_ops.stdlib_source()
    assert "function M.dispatch" in src and "M.ops" in src


def test_dll_exports_injector_config_hook():
    data = nh.DLL_PATH.read_bytes()
    assert data[:2] == b"MZ"
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    opt = pe + 24
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe + 20)[0]
    exp_rva = struct.unpack_from("<I", data, opt + 112)[0]
    assert exp_rva
    secs = []
    for i in range(nsec):
        o = opt + opt_size + i * 40
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, o + 8)
        secs.append((vaddr, max(vsize, rsize), rptr))

    def r2o(rva: int) -> int:
        for va, vs, rp in secs:
            if va <= rva < va + vs:
                return rp + (rva - va)
        raise AssertionError(f"rva {rva:#x} not mapped")

    eo = r2o(exp_rva)
    n_names = struct.unpack_from("<I", data, eo + 24)[0]
    addr_names = r2o(struct.unpack_from("<I", data, eo + 32)[0])
    names = set()
    for i in range(n_names):
        no = r2o(struct.unpack_from("<I", data, addr_names + i * 4)[0])
        names.add(data[no:data.index(b"\0", no)].decode("ascii", "replace"))
    assert {"MwBridgeHookProc", "MwBridgeSetConfig"} <= names


def test_no_hardcoded_machine_paths_in_shipped_sources():
    banned = ("D:\\Project", "D:/Project", "D:\\花生", "D:/花生", "MIINIWORLD")
    roots = [REPO / "minworld_mcp", REPO / "tools", REPO / "pyproject.toml", REPO / "server.py"]
    hits = []
    for root in roots:
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.suffix.lower() in {".py", ".cpp", ".bat", ".toml", ".lua", ".json"}]
        for f in files:
            if "__pycache__" in f.parts:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            for token in banned:
                if token in text:
                    hits.append(f"{f.relative_to(REPO)}: {token}")
    assert not hits, f"hardcoded machine paths found: {hits}"


def test_default_config_has_no_hardcoded_install_dir(monkeypatch):
    monkeypatch.delenv("MW_GAME_INSTALL_DIR", raising=False)
    cfg = config.default_config()
    assert cfg["game_install_dir"] == ""
    assert cfg["official_mcp_url"].startswith("http://127.0.0.1:7800")


def test_launcher_bat_is_generated_portably(tmp_path, monkeypatch):
    monkeypatch.setattr(launchers, "RUNTIME_DIR", tmp_path / "rt")
    monkeypatch.setattr(launchers, "REPO_ROOT", tmp_path / "somewhere")
    p = launchers.ensure_launcher_bat("native_helper", idle_timeout=60, max_seconds=120)
    text = p.read_text(encoding="mbcs" if sys.platform == "win32" else "utf-8")
    assert p.parent == tmp_path / "rt" / "tools"
    assert "-m minworld_mcp.native_helper" in text
    assert str(Path(sys.executable).resolve()) in text
    assert "--idle-timeout 60 --max-seconds 120" in text
    assert str(tmp_path / "somewhere") in text  # cwd comes from config, not a baked-in path


def test_package_runs_from_foreign_cwd_with_isolated_runtime(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO)
    env["MW_RUNTIME_DIR"] = str(tmp_path / "isolated_runtime")
    code = (
        "import json; from minworld_mcp import config; "
        "script = config.get_lua_script(); "
        "print(json.dumps({'runtime': str(config.RUNTIME_DIR), 'lua_ok': '__MW_BRIDGE_DIR__' not in script, "
        "'token_ok': len(config.get_channel_token()) > 0, 'lua_path': str(config.LUA_TEMPLATE_PATH.exists())}))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout.strip().splitlines()[-1])
    assert Path(data["runtime"]) == (tmp_path / "isolated_runtime").resolve()
    assert data["lua_ok"] and data["token_ok"] and data["lua_path"]
    assert (tmp_path / "isolated_runtime" / "channel_token.txt").exists()


def test_module_entrypoint_and_console_script_declared():
    main_py = Path(config.__file__).resolve().parent / "__main__.py"
    assert main_py.exists()
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'minworld-mcp = "minworld_mcp.server:main"' in pyproject
    assert 'resources/*.lua' in pyproject and 'native/*.dll' in pyproject


def test_launcher_bat_name_matches_repo_tools(tmp_path, monkeypatch):
    repo_tools = Path(__file__).resolve().parent.parent / "tools"
    repo_bat = repo_tools / "start_native_bridge_admin.bat"
    assert repo_bat.exists()
    monkeypatch.setattr(launchers, "RUNTIME_DIR", tmp_path / "rt")
    monkeypatch.setattr(launchers, "REPO_ROOT", tmp_path / "somewhere")
    p = launchers.ensure_launcher_bat("native_helper")
    assert p.name == "start_native_bridge_admin.bat"  # generated copy matches the documented repo name
    # In a repo checkout the tracked tools/ copy is preferred over generating a runtime duplicate
    monkeypatch.setattr(launchers, "REPO_ROOT", repo_tools.parent)
    assert launchers.prefer_repo_launcher("native_helper") == repo_bat
    assert launchers.resolve_launcher_bat("native_helper") == repo_bat
