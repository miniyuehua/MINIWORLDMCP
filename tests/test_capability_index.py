"""Anti-staleness contract for capability index & version-rebase pattern helpers."""
from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_capability_index_files_match_generator():
    bci = _load("build_capability_index", "tools/build_capability_index.py")
    md, machine = bci.render()
    assert (REPO / "docs" / "capability_index.md").read_text(encoding="utf-8") == md
    import json
    disk_json = json.loads((REPO / "runtime" / "capability_index.json").read_text(encoding="utf-8"))
    assert disk_json == machine and machine["mcp_tool_count"] == 42


def test_capability_index_matches_live_server_tools():
    from minworld_mcp import server
    live = {t.name for t in server.mcp._tool_manager.list_tools()}
    import json
    data = json.loads((REPO / "runtime" / "capability_index.json").read_text(encoding="utf-8"))
    indexed = {t["name"] for t in data["mcp_tools"]}
    assert live == indexed and len(live) == 42


def test_version_rebase_pattern_search_handles_wildcards_and_shift():
    import pytest
    pytest.importorskip("capstone")
    vr = _load("version_rebase", "tools/version_rebase.py")

    class FakePE:
        tva = 0x1000

    # Pattern: 48 8d 05 [rip disp32 masked] c3  ->  48 8d 05 ?? ?? ?? ?? c3
    pat = "48 8d 05 ?? ?? ?? ?? c3"
    pe = FakePE()
    # Two candidates with different rip-relative disp32 values at 0x1100 and 0x2200 (offset from tva)
    buf = bytearray(b"\x90" * 0x3000)
    off1, off2 = 0x100, 0x1200
    # 7-byte instruction: 48 8d 05 disp32 + 1-byte c3
    ins1 = bytes([0x48, 0x8D, 0x05, 0xAA, 0xBB, 0xCC, 0xDD]) + b"\xc3"
    ins2 = bytes([0x48, 0x8D, 0x05, 0x01, 0x02, 0x03, 0x04]) + b"\xc3"
    buf[off1:off1 + len(ins1)] = ins1
    buf[off2:off2 + len(ins2)] = ins2
    pe.tdata = bytes(buf)

    found = vr.find_pattern_in_text(pe, pat)
    assert sorted(found) == sorted([pe.tva + off1, pe.tva + off2])
    # Relocation from an old (stale) address picks exactly these candidates; caller refuses ambiguous when len != 1
    assert len(found) == 2

    # Non-wildcard mismatch must NOT match (mutate opcode byte)
    bad = bytearray(pe.tdata)
    bad[off2] = 0x49
    pe.tdata = bytes(bad)
    assert vr.find_pattern_in_text(pe, pat) == [pe.tva + off1]
