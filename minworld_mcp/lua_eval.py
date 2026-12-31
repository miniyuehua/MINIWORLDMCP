"""Lua scratch execution + chat-tag readback bridge.

MiniWorld's UGC sandbox has no file IO (verified: ``io.open`` / ``SaveToFile``
/ ``getStdioRoot`` / ``os.execute`` are all nil), so a normal file bridge can't
work. This module transports one-shot Lua executions over what *is* available:

  * **Write path** — the built-in official MCP (``127.0.0.1:7800/mcp``) tool
    ``create_script_component`` with a fixed ``uiid`` (in-place update ⇒ the
    game restarts the component ⇒ our code runs).
  * **Read path** — the Lua code prints its result with
    ``Chat:SendSystemMsg``; Python screenshots the window, crops the chat
    column, runs OCR (rapidocr) and decodes the tagged messages.

Wire format (per chat message, 1 rendered row):

    Q<letter>:xx yy zz ...     (each pair is 2 nibbles → 1 byte)

* 4 payload bytes + 1 checksum byte per message, 10 nibbles = 5 pairs.
* letters are grouped in pairs separated by spaces: long letter runs and
  digit runs are blanked by the game's chat filter (``**``), grouping breaks
  the match.
* the first payload byte is a random salt (from ``os.time()``) so retries
  produce different text and dodge deterministic word filters.
* payload = ``"OK\\t" .. tostring(result)`` or ``"ERR\\t" .. error``.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

# 16 lowercase letters, no digits, no `l` (OCR-safe-ish).
ALPHA = "ghijkmnopqrstuvw"
ALPHA_INDEX = {c: i for i, c in enumerate(ALPHA)}
# common OCR digit-for-letter swaps inside payload runs
_OCR_FIX = str.maketrans({"0": "o", "1": "i"})

DATA_BYTES = 4        # payload bytes per chat message
MAX_CHUNKS = 5        # chat column shows ~6 lines; 5 one-row chunks is safe


def encode_payload(data: bytes) -> str:
    """Base-16 encode bytes into the 16-letter alphabet."""
    out: List[str] = []
    for b in data:
        out.append(ALPHA[(b >> 4) & 0x0F])
        out.append(ALPHA[b & 0x0F])
    return "".join(out)


def decode_payload(text: str) -> bytes:
    """Decode base-16 payload; non-alphabet chars (spaces, OCR noise) drop."""
    chars = [c for c in text.lower() if c in ALPHA_INDEX]
    if len(chars) % 2:
        chars = chars[:-1]
    return bytes((ALPHA_INDEX[chars[i]] << 4) | ALPHA_INDEX[chars[i + 1]]
                 for i in range(0, len(chars), 2))


def checksum8(data: bytes) -> int:
    return sum(data) & 0xFF


_LUA_TEMPLATE = r"""
local Script = {}
local ALPHA = "ghijkmnopqrstuvw"
local function enc(s)
  local out = {}
  for i = 1, #s do
    local b = s:byte(i)
    local hi = math.floor(b / 16)
    local lo = b - hi * 16
    out[#out + 1] = ALPHA:sub(hi + 1, hi + 1) .. ALPHA:sub(lo + 1, lo + 1)
  end
  return table.concat(out)
end
local function sum8(s)
  local t = 0
  for i = 1, #s do t = (t + s:byte(i)) % 256 end
  return t
end
function Script:OnStart()
  local ok, res = pcall(function()
__USER_CODE__
  end)
  local s
  if ok then
    s = "OK\t" .. tostring(res)
  else
    local msg = tostring(res)
    msg = msg:gsub('%[string "[^"]*"%]', "")
    s = "ERR\t" .. msg
  end
  local clk = 0
  if type(os.clock) == "function" then clk = math.floor(os.clock() * 997) end
  local key = (math.floor(os.time()) * 37 + clk) % 256
  local salt = string.char(key)
  local run = "__RUN__"
  local scrambled = {}
  for i = 1, #s do
    scrambled[i] = string.char((s:byte(i) + key) % 256)
  end
  local body = salt .. string.char(#s % 256) .. table.concat(scrambled)
  if #body > 20 then body = body:sub(1, 20) end
  local idx = 0
  for i = 1, #body, 4 do
    if idx >= 5 then break end
    local chunk = body:sub(i, i + 3)
    local payload = enc(chunk .. string.char(sum8(chunk)))
    local spaced = payload:gsub("..", "%0 ")
    local tag = string.char(97 + idx)
    idx = idx + 1
    pcall(function() Chat:SendSystemMsg("Q" .. run .. tag .. ":" .. spaced) end)
  end
end
Script.openFnArgs = {}
return Script
"""


def build_script(user_code: str, run: str = "a") -> str:
    """Build the runner script for ``user_code`` (a Lua chunk, may return).

    ``run`` is a single a-z letter embedded into every chat chunk so Python can
    tell this run's messages apart from older messages still on screen.
    """
    if not (len(run) == 1 and "a" <= run <= "z"):
        raise ValueError("run must be one a-z letter")
    return (_LUA_TEMPLATE
            .replace("__USER_CODE__", user_code)
            .replace("__RUN__", run))


def parse_r_messages(lines: List[str]) -> Tuple[Dict[str, List[str]], List[str]]:
    """Parse ``Q<run><chunk>:xx yy ...`` rows from OCR text lines.

    Each run of the script uses one run letter and lettered chunks (a, b, c…).
    Older runs can still be visible in the chat column, so all runs are
    returned: ``({run_letter: [chunk bodies in order]}, other_lines)``.
    """
    runs: Dict[str, Dict[int, str]] = {}
    others: List[str] = []
    last: Optional[Tuple[str, int]] = None
    for raw in lines:
        line = (raw or "").strip()
        if not line:
            continue
        cleaned = line.replace(" ", "").translate(_OCR_FIX)
        m = re.search(r"Q([a-z])([a-z])[:;.]([a-z]+)", cleaned, re.I)
        if m:
            run = m.group(1).lower()
            idx = ord(m.group(2).lower()) - 97
            runs.setdefault(run, {})[idx] = m.group(3).lower()
            last = (run, idx)
            continue
        if last is not None and re.fullmatch(r"[a-zA-Z]+", cleaned):
            run, idx = last
            d = runs.setdefault(run, {})
            d[idx] = d.get(idx, "") + cleaned.lower()
            continue
        others.append(raw)
    ordered = {}
    for run, d in runs.items():
        if not d:
            continue
        # keep gaps as empty strings so a missing chunk is detected downstream
        ordered[run] = [d.get(k, "") for k in range(max(d) + 1)]
    return ordered, others


def decode_chunks(chunks: List[str]) -> Tuple[bool, bytes, List[int]]:
    """Decode per-chunk payloads with checksum verification.

    Returns ``(all_ok, body_bytes, bad_chunk_numbers)``.
    """
    data = bytearray()
    bad: List[int] = []
    for n, body in enumerate(chunks, start=1):
        raw = decode_payload(body)
        if len(raw) < 2 or len(raw) > DATA_BYTES + 1:
            bad.append(n)
            continue
        payload, csum = raw[:-1], raw[-1]
        if checksum8(payload) != csum:
            bad.append(n)
            continue
        data.extend(payload)
    return (len(bad) == 0 and len(chunks) > 0), bytes(data), bad


def decode_detail(chunks: List[str]) -> Tuple[bool, Tuple[bool, str]]:
    """Returns ``(transport_ok, (exec_ok, text))``."""
    if not chunks:
        return False, (False, "")
    good, body, bad = decode_chunks(chunks)
    if bad or not good or not body:
        return False, (False, "")
    key = body[0]
    if len(body) < 2:
        return False, (False, "")
    declared_len = body[1]
    s = bytes((b - key) % 256 for b in body[2:])  # drop header, undo scramble
    if len(s) != declared_len:
        return False, (False, "")
    if s.startswith(b"OK\t"):
        return True, (True, s[3:].decode("utf-8", errors="replace"))
    if s.startswith(b"ERR\t"):
        return True, (False, s[4:].decode("utf-8", errors="replace"))
    return False, (False, "")


def decode_result(chunks: List[str]) -> Tuple[bool, str]:
    """Decode chunks into ``(exec_ok, text)`` (False/empty on corrupt read)."""
    ok, detail = decode_detail(chunks)
    if not ok:
        return False, ""
    return detail


def validate_lua(user_code: str) -> Tuple[bool, str]:
    """Best-effort syntax check of ``user_code`` using a local Lua parser.

    Returns ``(ok, error_message)``. Falls back to ``(True, "")`` when the
    optional ``luaparser`` package is unavailable.
    """
    try:
        from luaparser import ast
    except Exception:
        return True, ""
    wrapped = "local __function__ = function()\n" + user_code + "\nend"
    try:
        ast.parse(wrapped)
    except Exception as exc:  # syntax error
        return False, str(exc).splitlines()[0][:200]
    return True, ""


# --- screen readback ---------------------------------------------------------

CHAT_REGION = (860, 100, 1280, 430)   # (x0, y0, x1, y1) at 1280x720 client


def read_chat_lines(image_path: str, region: Tuple[int, int, int, int] = CHAT_REGION) -> List[str]:
    """OCR the chat column and return the text lines."""
    import numpy as np
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR

    im = Image.open(image_path).convert("RGB")
    crop = im.crop(region)
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    res, _ = RapidOCR()(np.array(crop))
    return [r[1] for r in (res or [])]
