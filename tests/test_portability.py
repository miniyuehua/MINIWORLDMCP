"""Portability guards: bundled resources, no machine-specific paths, portable launchers and wheels."""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from minworld_mcp import config, launchers, native_helper as nh, native_ops

REPO = Path(__file__).resolve().parent.parent


def test_resources_are_inside_package():
    pkg = Path(config.__file__).resolve().parent
    for path in (config.PROFILE_PATH, nh.DLL_PATH, native_ops.STDLIB_PATH):
        assert path.exists(), f"missing bundled resource: {path}"
        assert pkg in path.resolve().parents, f"resource must live inside the package: {path}"
    assert nh.DLL_PATH.suffix.lower() == ".dll"
    assert native_ops.STDLIB_PATH.suffix.lower() == ".lua"
    assert native_ops.stdlib_version() == "1.4.1"
    src = native_ops.stdlib_source()
    assert "function M.dispatch" in src and "M.ops" in src


def test_dead_file_bridge_artifacts_removed():
    for rel in (
        "minworld_mcp/bridge.py",
        "minworld_mcp/script_bootstrap.py",
        "minworld_mcp/resources/bridge.lua",
        "minworld_mcp/resources/script_bootstrap.default.json",
        "minworld_mcp/resources/script_bootstrap.json",
    ):
        assert not (REPO / rel).exists(), f"dead file bridge artifact still present: {rel}"
    pkg_files = {p.name for p in (REPO / "minworld_mcp").glob("*.py")}
    assert "bridge.py" not in pkg_files and "script_bootstrap.py" not in pkg_files
    res_files = {p.name for p in (REPO / "minworld_mcp" / "resources").iterdir() if p.is_file()}
    assert res_files == {"native_stdlib.lua", "resource_import.default.json", "slot_semantics.json"}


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
    banned = ("D:\\Project", "D:/Project", "D:\\花生", "D:/花生", "MIINIWORLD", "C:\\Users\\www", "C:/Users/www")
    roots = [REPO / "minworld_mcp", REPO / "tools", REPO / "pyproject.toml", REPO / "setup.py", REPO / "server.py"]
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


def test_default_config_has_no_hardcoded_install_dir_and_no_dead_keys(monkeypatch, tmp_path):
    monkeypatch.delenv("MW_GAME_INSTALL_DIR", raising=False)
    cfg = config.default_config()
    assert cfg["game_install_dir"] == ""
    assert cfg["official_mcp_url"].startswith("http://127.0.0.1:7800")
    for dead in ("bridge_dir", "command_timeout", "script_recipe_path"):
        assert dead not in cfg
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    for dead in ("bridge_dir", "command_timeout", "script_recipe_path"):
        with pytest.raises(ValueError):
            config.update_config({dead: "x"})


def test_launcher_bat_is_generated_portably(tmp_path, monkeypatch):
    rt = tmp_path / "rt"
    monkeypatch.setattr(launchers, "RUNTIME_DIR", rt)
    monkeypatch.setattr(launchers, "REPO_ROOT", tmp_path / "somewhere")
    p = launchers.ensure_launcher_bat("native_helper", idle_timeout=60, max_seconds=120)
    text = p.read_text(encoding="mbcs" if sys.platform == "win32" else "utf-8")
    assert p.parent == rt / "tools"
    assert p.name == "start_native_bridge_admin.bat"
    assert "-m minworld_mcp.native_helper" in text
    assert str(Path(sys.executable).resolve()) in text
    assert "--idle-timeout 60 --max-seconds 120" in text

    env_file = launchers.launcher_env_path("native_helper")
    assert env_file.exists() and env_file.parent == rt / "tools"
    env_text = env_file.read_text(encoding="mbcs" if sys.platform == "win32" else "utf-8")
    assert f'set "MW_RUNTIME_DIR={rt}"' in env_text
    assert f'set "PYTHONPATH={launchers.PACKAGE_DIR.parent}"' in env_text
    # env.cmd must be re-applied after UAC self-elevation (elevation drops environment variables)
    assert text.count(f'call "{env_file}"') == 2


def test_resolve_launcher_bat_always_returns_generated_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(launchers, "RUNTIME_DIR", tmp_path / "rt")
    monkeypatch.setattr(launchers, "REPO_ROOT", REPO)
    monkeypatch.delenv("MW_RUNTIME_DIR", raising=False)
    p = launchers.resolve_launcher_bat("native_helper")
    assert p == tmp_path / "rt" / "tools" / "start_native_bridge_admin.bat"
    assert p.exists()


def test_package_runs_from_foreign_cwd_with_isolated_runtime(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO)
    env["MW_RUNTIME_DIR"] = str(tmp_path / "isolated_runtime")
    code = (
        "import json; from minworld_mcp import config, native_ops, server; "
        "tools = server.mcp._tool_manager.list_tools(); "
        "print(json.dumps({'runtime': str(config.RUNTIME_DIR), "
        "'stdlib_ok': native_ops.STDLIB_PATH.exists(), 'dll_ok': config.NATIVE_DIR.joinpath('mw_bridge.dll').exists(), "
        "'tools': len(tools), 'has_bridge_tool': any(t.name == 'mw_bridge_status' for t in tools)}))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout.strip().splitlines()[-1])
    assert Path(data["runtime"]) == (tmp_path / "isolated_runtime").resolve()
    assert data["stdlib_ok"] and data["dll_ok"]
    assert data["tools"] == 37 and data["has_bridge_tool"] is False


def test_module_entrypoint_and_console_script_declared():
    main_py = Path(config.__file__).resolve().parent / "__main__.py"
    assert main_py.exists()
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'minworld-mcp = "minworld_mcp.server:main"' in pyproject
    assert 'resources/*.lua' in pyproject and 'native/*.dll' in pyproject


def test_wheel_tag_and_clean_install_outside_repo(tmp_path):
    """Build a wheel from a clean source copy, verify win_amd64 tag, install to --target and import from a CJK cwd."""
    src_dir = tmp_path / "src_copy"
    src_dir.mkdir()
    shutil.copy2(REPO / "pyproject.toml", src_dir / "pyproject.toml")
    shutil.copy2(REPO / "setup.py", src_dir / "setup.py")
    shutil.copytree(REPO / "minworld_mcp", src_dir / "minworld_mcp", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", str(wheel_dir), str(src_dir)],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    wheels = list(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    whl = wheels[0]
    assert whl.name.endswith("-py3-none-win_amd64.whl"), f"unexpected wheel tag: {whl.name}"

    with zipfile.ZipFile(whl) as zf:
        names = set(zf.namelist())
    assert "minworld_mcp/native/mw_bridge.dll" in names
    assert "minworld_mcp/resources/native_stdlib.lua" in names
    assert "minworld_mcp/resources/resource_import.default.json" in names
    assert "minworld_mcp/bridge.py" not in names
    assert "minworld_mcp/script_bootstrap.py" not in names
    assert "minworld_mcp/resources/bridge.lua" not in names

    target = tmp_path / "installed_site"
    proc2 = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-index", "--target", str(target), str(whl)],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert proc2.returncode == 0, proc2.stderr[-2000:]

    foreign_cwd = tmp_path / "中文工作目录"
    foreign_cwd.mkdir()
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("MW_RUNTIME_DIR", "MW_MCP_ROOT")
    }
    env["PYTHONPATH"] = str(target)
    env["MW_RUNTIME_DIR"] = str(tmp_path / "installed_runtime")
    check = (
        "import json, sys, minworld_mcp, minworld_mcp.config as c, minworld_mcp.native_ops as no; "
        "from minworld_mcp import server; "
        "print(json.dumps({'pkg': minworld_mcp.__file__, 'runtime': str(c.RUNTIME_DIR), "
        f"'ver': no.stdlib_version(), 'dll_in_target': str(c.NATIVE_DIR).startswith({str(target)!r}), "
        "'tools': len(server.mcp._tool_manager.list_tools())}))"
    )
    out = subprocess.run([sys.executable, "-c", check], cwd=str(foreign_cwd), env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout.strip().splitlines()[-1])
    assert Path(data["pkg"]).resolve().is_relative_to(target.resolve())
    assert data["dll_in_target"] is True and data["ver"] == "1.4.1" and data["tools"] == 37
