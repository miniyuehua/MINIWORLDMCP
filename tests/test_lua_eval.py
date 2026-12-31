"""Tests for the chat-readback Lua execution bridge (no game needed)."""
from __future__ import annotations

from lupa import lua51

import minworld_mcp.lua_eval as LE


def _run_in_lua(code_str: str, run: str = "q"):
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(
        "_sink = {}; Chat = { SendSystemMsg = function(self, s) table.insert(_sink, s) end };"
        " os = { time = function() return 1234 end, clock = function() return 0.567 end }"
    )
    lua.eval("function(src) local f = assert(loadstring(src)); local S = f(); S:OnStart() end")(
        LE.build_script(code_str, run)
    )
    return [v for v in lua.globals()._sink.values()]


def test_roundtrip_ok_and_error():
    out = _run_in_lua('return "hello world"')
    runs, _ = LE.parse_r_messages(out)
    assert "q" in runs
    assert LE.decode_detail(runs["q"]) == (True, (True, "hello world"))

    out = _run_in_lua('error("boom")')
    runs, _ = LE.parse_r_messages(out)
    ok, (exec_ok, text) = LE.decode_detail(runs["q"])
    assert ok and not exec_ok and "boom" in text


def test_parse_uses_run_letter_and_ignores_old_messages():
    lines = [
        "[房间]Qaa:gh ij",     # old run a
        "[房间]Qab:km np",
        "[房间]Qza:gh ij",     # new run z after a
    ]
    runs, _ = LE.parse_r_messages(lines)
    assert list(runs) == ["a", "z"]
    assert runs["z"][0] == "ghij"


def test_missing_middle_chunk_detected_as_gap():
    # drop the third message (chunk c) → gap must invalidate the readback
    out = _run_in_lua('return "' + "x" * 10 + '"')
    runs, _ = LE.parse_r_messages(out)
    assert len(runs["q"]) == 4 and LE.decode_result(runs["q"])[0]
    dropped = out[:2] + out[3:]
    runs2, _ = LE.parse_r_messages(dropped)
    assert len(runs2["q"]) == 4
    assert not LE.decode_result(runs2["q"])[0]


def test_validate_lua_syntax():
    ok, err = LE.validate_lua("return 1+1")
    assert ok and err == ""
    ok, err = LE.validate_lua("return (((")
    assert not ok and err


def test_truncated_result_fails_instead_of_returning_empty():
    # 30-char result overflows the 20-byte body → must NOT decode as ""
    out = _run_in_lua('return "' + "x" * 30 + '"')
    runs, _ = LE.parse_r_messages(out)
    ok, detail = LE.decode_detail(runs["q"])
    assert not ok
