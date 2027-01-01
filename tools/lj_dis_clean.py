"""Clean offline LuaJIT disassembler for MiniWorld's custom LuaJIT (header 0x90).

Uses an EXTERNAL lua51_copy.dll (never inside the game process!) and jit.util to
read bytecode, then applies a straight-line symbolic register tracker so CALL
sites show concrete constant/global/field expressions.

Usage:
  python tools/lj_dis_clean.py <file.luac> [more.luac ...]   # writes .clean.txt
  python tools/lj_dis_clean.py --filter <name_substr> <file.luac>

Verified opcode facts (calibrated via loadstring on lua51_copy.dll, 2027-01-01):
  op 66 = CALL   A=base reg, B=nargs+1 (0=mult), C=nresults+1 (0=mult) -> C in {0,1}: nres=0
           (measured: call_0_1 -> 66 A=1 B=1 C=2; call_0_0 -> 66 A=1 B=1 C=1)
           NOTE: in dump strings C field of tuple is B! Encoding here is
           w: op=w%256, A=(w>>8)&255, C=(w>>16)&255, B=(w>>24)&255.
           In call_0_1 raw was "66:1:2:1" meaning op=66,A=1,B=2,C=1? Verify:
           calib print format was (op, A, B, C, D). call_0_1 had 66:1:2:1 -> B=2, C=1!
           So CALL: B = nresults+1, C = nargs+1 (STANDARD LuaJIT order A B C)!
  op 67 = CALLM A=base, B=nresults+1, C=nargs+1(low)
  op 68 = CALLT A=base, B=nargs+1 (tail call)
  op 63 = UCLO  A=upvalue base reg, jump target = pc + (D - 32768)
  op 64 = FNEW  A=dst reg, D=KGC proto index (0-based: funck(f, -(D+1)))
  op 88 = JMP   A=unused, jump target = pc + (D - 32768)
  TGETS/TSETS: field KGC index is C (K[C] = funck(f, -(C+1))); B = table reg (for TGETS; for TSETS A=value? check below)
  KSTR/GGET/GSET/TDUP: KGC index is D.
"""
import ctypes
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ROOT = os.environ.get("MW_ROUTE_C_TEST_DIR") or os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming")), "miniworddata112", "route_c_test"
)
DLL_PATH = os.path.join(DEFAULT_ROOT, "lua51_copy.dll")
OPMAP = json.load(open(os.path.join(REPO, "runtime", "lua_opmap_full.json"), encoding="utf-8"))

# Inner Lua script: dumps per-proto KGC list and raw words as JSON-free delimited text
INNER_LUA = r"""
local ju = require("jit.util")
local out = {}
local function esc(v)
  if type(v) == "string" then
    return (v:gsub("[\r\n\t\\|]", function(c)
      return ({["\r"]="\\r",["\n"]="\\n",["\t"]="\\t",["\\"]="\\\\",["|"]="\\p"})[c]
    end))
  end
  return tostring(v)
end
local visited = {}
local function walk(f, path, depth)
  if depth > 16 or visited[f] then return end
  visited[f] = true
  local ok, info = pcall(ju.funcinfo, f)
  if not ok or not info or not info.bytecodes then return end
  out[#out+1] = string.format("FUNC|%s|%d|%d|%d|%d", path, info.linedefined or -1, info.lastlinedefined or -1, info.parameters or -1, info.bytecodes or 0)
  local nkgc = info.gcconsts or 0
  for i = 1, nkgc do
    local okc, kv = pcall(ju.funck, f, -i)
    local t = type(kv)
    if okc and (t == "string" or t == "number" or t == "boolean" or t == "nil") then
      out[#out+1] = string.format("KGC|%s|%s|%s|%s", tostring(path), tostring(i-1), tostring(t), esc(kv))
    elseif okc and t == "proto" then
      out[#out+1] = string.format("KGC|%s|%s|proto|", tostring(path), tostring(i-1))
    else
      out[#out+1] = string.format("KGC|%s|%s|other|", tostring(path), tostring(i-1))
    end
  end
  for i = 1, (info.upvalues or 0) do
    local oku, uvn = pcall(ju.funcuvname, f, i)
    out[#out+1] = string.format("UV|%s|%s|%s", tostring(path), tostring(i-1), tostring(oku and uvn or ("uv"..tostring(i))))
  end
  for pc = 1, (info.bytecodes or 1) - 1 do
    local okb, w = pcall(ju.funcbc, f, pc)
    if okb and (type(w) == "number" or type(w) == "cdata") then
      w = tonumber(w)
      if w < 0 then w = w + 4294967296 end
      local line = 0
      local okl, ln = pcall(ju.currentline, f, pc) -- may fail outside debug hook
      out[#out+1] = string.format("BC|%s|%s|%s", tostring(path), tostring(pc), tostring(w))
    end
  end
  for i = 1, nkgc do
    local okc, kv = pcall(ju.funck, f, -i)
    if okc and type(kv) == "proto" then
      walk(kv, path .. ".p" .. (i-1), depth + 1)
    end
  end
end
walk(__MAIN, "main", 0)
return table.concat(out, "\n")
"""


class CleanLJ:
    def __init__(self, dll_path=DLL_PATH):
        dll = self.dll = ctypes.CDLL(dll_path)
        dll.luaL_newstate.restype = ctypes.c_void_p
        dll.luaL_openlibs.argtypes = [ctypes.c_void_p]
        dll.luaL_loadbuffer.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
        dll.luaL_loadbuffer.restype = ctypes.c_int
        dll.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        dll.luaL_loadstring.restype = ctypes.c_int
        dll.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.lua_pcall.restype = ctypes.c_int
        dll.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        dll.lua_tolstring.restype = ctypes.c_void_p
        dll.lua_setfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        dll.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]
        dll.lua_close.argtypes = [ctypes.c_void_p]
        self.L = dll.luaL_newstate()
        dll.luaL_openlibs(self.L)

    def close(self):
        if self.L:
            self.dll.lua_close(self.L)
            self.L = None

    def parse_luac(self, path):
        bc = open(path, "rb").read()
        dll, L = self.dll, self.L
        rc = dll.luaL_loadbuffer(L, bc, len(bc), os.path.basename(path).encode())
        if rc != 0:
            raise RuntimeError(f"luaL_loadbuffer rc={rc} for {path}")
        dll.lua_setfield(L, -10002, b"__MAIN")
        if dll.luaL_loadstring(L, INNER_LUA.encode("utf-8")) != 0:
            raise RuntimeError("load inner lua failed")
        if dll.lua_pcall(L, 0, 1, 0) != 0:
            p = dll.lua_tolstring(L, -1, None)
            raise RuntimeError("inner pcall failed: " + (ctypes.string_at(p).decode("utf-8", "ignore") if p else ""))
        p = dll.lua_tolstring(L, -1, None)
        raw = ctypes.string_at(p).decode("utf-8", "ignore") if p else ""
        dll.lua_settop(L, 0)
        protos = {}
        cur = None
        for line in raw.splitlines():
            parts = line.split("|")
            tag = parts[0]
            if tag == "FUNC":
                path_id = parts[1]
                cur = {"path": path_id, "line0": int(parts[2]), "line1": int(parts[3]),
                       "params": int(parts[4]), "nbc": int(parts[5]), "kgc": {}, "uv": {}, "bc": {}}
                protos[path_id] = cur
            elif cur is None:
                continue
            elif tag == "KGC":
                idx = int(parts[2])
                cur["kgc"][idx] = ("<proto>" if parts[3] == "proto" else parts[4])
                if parts[3] == "proto":
                    cur["kgc"][idx] = "<proto>"
            elif tag == "UV":
                cur["uv"][int(parts[2])] = parts[3]
            elif tag == "BC":
                cur["bc"][int(parts[2])] = int(parts[3])
        return protos


def fmt_val(v):
    if isinstance(v, str):
        if v.startswith("_expr:"):
            return v[6:]
        if len(v) > 60:
            v = v[:60] + ".."
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def disasm_proto(p, protos):
    out = [f"=== {p['path']} line={p['line0']}..{p['line1']} params={p['params']} bc={p['nbc']} ==="]
    kgc = p["kgc"]
    uv = p["uv"]
    regs = {}
    for i in range(0, 64):
        regs[i] = f"_expr:R{i}"

    jump_targets = set()
    for pc, w in sorted(p["bc"].items()):
        op = w % 256
        D = (w >> 16) & 0xFFFF
        if op in (63, 77, 79, 82, 88) or (op in range(0, 16)):
            t = pc + (D - 32768)
            if 0 < t < p["nbc"]:
                jump_targets.add(t)

    def k(idx):
        return kgc.get(idx, f"K?{idx}")

    for pc in sorted(p["bc"].keys()):
        w = p["bc"][pc]
        op = w % 256
        A = (w >> 8) & 255
        C = (w >> 16) & 255
        B = (w >> 24) & 255
        D = C + B * 256
        sD = D - 65536
        name = OPMAP.get(str(op), f"OP{op}")
        txt = ""
        note = ""

        def r(i):
            return regs.get(i, f"_expr:R{i}")

        if pc in jump_targets:
            out.append(f"  -- L{pc} --")
            # invalidate registers at merge points conservatively? Keep simple linear values, mark prefix
        if op == 18:  # KSTR
            regs[A] = str(k(D)); txt = f"R{A} = {fmt_val(k(D))}"
        elif op == 20:  # KSHORT
            sd = D if D < 32768 else D - 65536
            regs[A] = sd; txt = f"R{A} = {sd}"
        elif op == 21:  # KNUM
            regs[A] = f"KN[{D}]"; txt = f"R{A} = KNUM[{D}]"
        elif op == 22:  # KPRI
            val = {0: "nil", 1: "false", 2: "true"}.get(D, f"pri{D}")
            regs[A] = val; txt = f"R{A} = {val}"
        elif op == 24:  # MOV
            regs[A] = regs.get(C, f"R{C}")
            txt = f"R{A} = {fmt_val(regs[A])}"
        elif op == 25:  # NOT
            regs[A] = f"(not {fmt_val(r(B))})" if "B" in locals() else f"(not R{B})"
            regs[A] = f"(not {fmt_val(r(D if B==0 else B))})"
            txt = f"R{A} = {regs[A]}"
        elif op == 27:  # LEN
            regs[A] = f"#{fmt_val(r(B))}"; txt = f"R{A} = {regs[A]}"
        elif op == 47:  # GGET (name in C or D?)
            kn = k(C) if C in kgc else k(D)
            regs[A] = "_expr:_G." + str(kn); txt = f"R{A} = _G.{k(C)}"
        elif op == 48:  # GSET
            txt = f"_G.{k(C)} = {fmt_val(r(A))}"
        elif op == 45:  # TNEW
            regs[A] = "{}"; txt = f"R{A} = {{}} (TNEW)"
        elif op == 46:  # TDUP
            regs[A] = f"TDUP(K[{D}])"; txt = f"R{A} = TDUP(K[{D}])"
        elif op == 50:  # TGETS: dst A, tbl B, key K[C]
            key = str(k(C))
            tbl = r(B)
            expr = f"{fmt_val(tbl)}.{key}"
            regs[A] = "_expr:" + expr; txt = f"R{A} = {expr}"
        elif op == 49:  # TGETV: dst A, tbl B, key R[C]
            expr = f"{fmt_val(r(B))}[{fmt_val(r(C))}]"
            regs[A] = "_expr:" + expr; txt = f"R{A} = {expr}"
        elif op == 51:  # TGETB
            expr = f"{fmt_val(r(B))}[{C}]"
            regs[A] = "_expr:" + expr; txt = f"R{A} = {expr}"
        elif op == 54:  # TSETS: val A, tbl B, key K[C]
            txt = f"{fmt_val(r(B))}.{k(C)} = {fmt_val(r(A))}"
        elif op == 53:  # TSETV: val A, tbl B, key R[C]
            txt = f"{fmt_val(r(B))}[{fmt_val(r(C))}] = {fmt_val(r(A))}"
        elif op == 55:  # TSETB
            txt = f"{fmt_val(r(B))}[{C}] = {fmt_val(r(A))}"
        elif op == 44:  # CAT: R[A] = R[B] .. ... .. R[C]
            parts = [fmt_val(regs.get(i, f"R{i}")) for i in range(B, C + 1)]
            regs[A] = "_expr:" + "..".join(parts) if all(len(x) < 40 for x in parts) else f"_expr:CAT(R{B}..R{C})"
            txt = f"R{A} = {regs[A][:100]}"
        elif op in (38, 39, 40, 41, 42, 43):
            sym = {38: "+", 39: "-", 40: "*", 41: "/", 42: "%", 43: "^"}[op]
            regs[A] = f"({fmt_val(r(C))}{sym}{fmt_val(r(B))})"
            txt = f"R{A} = {regs[A]}"
        elif op == 64:  # FNEW
            regs[A] = f"closure({p['path']}.p{D})"
            txt = f"R{A} = FNEW {p['path']}.p{D}"
        elif op == 58:  # UGET
            regs[A] = f"_expr:upval({uv.get(D, 'uv'+str(D))})"; txt = f"R{A} = UGET {uv.get(D, D)}"
        elif op == 63:  # UCLO
            txt = f"UCLO base=R{A} -> L{pc + (D - 32768)}"
        elif op == 66:  # CALL: A=base, B=nres+1 (or mult), C=nargs+1? Verified from calib: call_0_1 = op66,A=1,B=2,C=1 -> B is nres+1? Let's check both
            # From calib tuples (op, A, B, C, D):
            #   call_0_0: (66, A=1, B=1, C=1)  -> nargs=0 so C-1=0 (C=nargs+1), B-1=0 res -> B=nres+1
            #   call_0_1: (66, A=1, B=2, C=1)  -> nargs=0 so C=1, 1 res so B=2 -> CONFIRMED B=nres+1, C=nargs+1!
            nres = ("mult" if B == 0 else B - 1)
            nargs = ("mult" if C == 0 else C - 1)
            callee = r(A)
            nres = ("mult" if B == 0 else B - 1)
            nargs = ("mult" if C == 0 else C - 1)
            if nargs == "mult":
                argstr = "R%d..." % (A + 1)
            else:
                argstr = ", ".join(fmt_val(regs.get(i, f"_expr:R{i}")) for i in range(A + 2, A + 2 + int(nargs)))
            txt = f"CALL {fmt_val(callee)}({argstr})  [A=R{A}, B={B}, C={C}, nres={nres}]"
            if nres == "mult":
                for i in range(A, A + 6):
                    regs.pop(i, None)
            else:
                for i in range(int(nres)):
                    regs[A + i] = f"ret{i}({fmt_val(callee)[:28]})"
                if nres == 0:
                    pass
        elif op == 67:  # CALLM
            txt = f"CALLM R{A} (B={B}, C={C})"
        elif op == 68:  # CALLT
            txt = f"CALLT {fmt_val(r(A))} (B={B}, C={C})"
        elif op in (7, 8):  # ISEQS / ISNES (A or D is str K index)
            ki = D if D in kgc else C
            txt = f"{name} R{A}, {fmt_val(k(ki))} (else jmp L{pc+1 + (D - 32768) if op==88 else pc+2})"
        elif op in (1, 3, 4, 5):
            txt = f"{name} R{A}, R{D if op in (1,3,4,5) else B}"
        elif op == 88:  # JMP
            txt = f"JMP -> L{pc + (D - 32768)}"
        elif op == 14 or op == 15:
            txt = f"{name} R{A} (cond) jmp->L{pc + 1}"
        elif op == 76:
            txt = f"RET1 {fmt_val(r(A))}"
        elif op == 74:
            txt = f"RET R{A} (n={B})"
        elif op == 75:
            txt = "RET0"
        else:
            txt = f"{name} A={A} B={B} C={C} D={D}"
        out.append(f"  {pc:04d}: {txt}")
    return "\n".join(out)


def disasm_file(path, name_filter=None):
    cl = CleanLJ()
    try:
        protos = cl.parse_luac(path)
    finally:
        cl.close()
    chunks = []
    for pid, p in protos.items():
        if name_filter and name_filter not in pid:
            # allow filter by line range or KGC content
            ktxt = " ".join(str(v) for v in p["kgc"].values())
            if name_filter not in ktxt and f"{p['line0']}..{p['line1']}" != name_filter:
                continue
        chunks.append(disasm_proto(p, protos))
    return "\n\n".join(chunks)


if __name__ == "__main__":
    args = sys.argv[1:]
    nf = None
    if args and args[0] == "--filter":
        nf = args[1]
        args = args[2:]
    for fp in args:
        txt = disasm_file(fp, nf)
        out = fp[:-5] + ".clean.txt" if fp.endswith(".luac") and not nf else None
        if out:
            open(out, "w", encoding="utf-8").write(txt)
            print(f"WROTE {out} ({len(txt)} bytes)")
        else:
            print(txt)
