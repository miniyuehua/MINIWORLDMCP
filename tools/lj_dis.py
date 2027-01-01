import ctypes, sys, os, json

ROOT = os.environ.get("MW_ROUTE_C_TEST_DIR") or os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming")), "miniworddata112", "route_c_test"
)
DLL_PATH = os.path.join(ROOT, "lua51_copy.dll")

OPMAP = json.load(open(os.path.join(ROOT, "opmap.json"), encoding="utf-8"))
OPMAP.update({"58":"UGET","59":"USETV","60":"USETS","61":"USETN","62":"USETP","64":"FNEW"})

INNER_LUA = r"""
local ju = require("jit.util")
local out = {}
local function sfmt(v)
  if type(v) == "string" then return string.format("%q", v:sub(1, 140)) end
  if type(v) == "number" or type(v) == "boolean" then return tostring(v) end
  return "<" .. type(v) .. ">"
end
local visited = {}
local counter = 0
local function walk(f, path, depth)
  if depth > 14 or visited[f] then return end
  visited[f] = true
  local ok, info = pcall(ju.funcinfo, f)
  if not ok or not info or not info.bytecodes then return end
  counter = counter + 1
  out[#out+1] = string.format("=== FUNC path=%s line=%d..%d params=%s bc=%s kgc=%s kn=%s nups=%s src=%s ===",
    tostring(path), info.linedefined or -1, info.lastlinedefined or -1,
    tostring(info.parameters), tostring(info.bytecodes), tostring(info.gcconsts), tostring(info.nconsts), tostring(info.upvalues), tostring(info.source))
  local uvnames = {}
  for i = 1, (info.upvalues or 0) + 2 do
    local oku, uvn = pcall(ju.funcuvname, f, i)
    if oku and uvn then uvnames[#uvnames+1] = tostring(i) .. ":" .. tostring(uvn) end
  end
  if #uvnames > 0 then out[#out+1] = "UPVALUES: " .. table.concat(uvnames, ", ") end
  local sizekgc = info.gcconsts or 0
  local kgc = {}
  local kstrs = {}
  for i = 1, sizekgc do
    local okc, kv = pcall(ju.funck, f, -i)
    if okc then kgc[i] = kv end
    if type(kv) == "proto" then
      kstrs[#kstrs+1] = string.format("K%d=<proto>", i-1)
    elseif kv ~= nil then
      kstrs[#kstrs+1] = string.format("K%d=%s", i-1, sfmt(kv))
    end
  end
  if #kstrs > 0 then out[#out+1] = "KGC: " .. table.concat(kstrs, " | ") end
  local sizebc = info.bytecodes or 0
  for pc = 1, sizebc - 1 do
    local okb, w = pcall(ju.funcbc, f, pc)
    if okb and type(w) == "number" then
      if w < 0 then w = w + 4294967296 end
      local op = w % 256
      local A = math.floor(w / 256) % 256
      local C = math.floor(w / 65536) % 256
      local B = math.floor(w / 16777216) % 256
      local D = C + B * 256
      local sD = D >= 32768 and D - 65536 or D
      local name = OP_NAMES_L[tostring(op)] or ("OP" .. op)
      local note = ""
      if kgc[D+1] ~= nil and type(kgc[D+1]) ~= "proto" then
        note = " ; K[D]=" .. sfmt(kgc[D+1]):sub(1,90)
      elseif type(kgc[D+1]) == "proto" then
        note = " ; CHILD_PROTO K[" .. D .. "]"
      end
      out[#out+1] = string.format("  %04d: %-12s A=%d B=%d C=%d D=%d sD=%d%s", pc, name, A, B, C, D, sD, note)
    end
  end
  for i = 1, sizekgc do
    if type(kgc[i]) == "proto" then
      walk(kgc[i], path .. ".p" .. (i-1), depth + 1)
    end
  end
end
walk(__MAIN, "main", 0)
return table.concat(out, "\n")
"""

class LJState:
    def __init__(self):
        dll = self.dll = ctypes.CDLL(DLL_PATH)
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
        tbl = "OP_NAMES_L = {" + ",".join('["%s"]="%s"' % (k, v) for k, v in OPMAP.items()) + "}"
        assert dll.luaL_loadstring(self.L, tbl.encode()) == 0
        assert dll.lua_pcall(self.L, 0, 0, 0) == 0

    def disasm_file(self, path, modname=b"mod"):
        bc = open(path, "rb").read()
        dll, L = self.dll, self.L
        rc = dll.luaL_loadbuffer(L, bc, len(bc), modname)
        if rc != 0:
            raise RuntimeError(f"loadbuffer failed rc={rc}")
        dll.lua_setfield(L, -10002, b"__MAIN")
        assert dll.luaL_loadstring(L, INNER_LUA.encode("utf-8")) == 0
        rc3 = dll.lua_pcall(L, 0, 1, 0)
        p = dll.lua_tolstring(L, -1, None)
        txt = ctypes.string_at(p).decode("utf-8", "ignore") if p else f"no result rc3={rc3}"
        dll.lua_settop(L, 0)
        return txt

    def close(self):
        self.dll.lua_close(self.L)

if __name__ == "__main__":
    outdir = os.path.join(ROOT, "luac")
    files = sys.argv[1:]
    if not files:
        files = [os.path.join(outdir, f) for f in os.listdir(outdir) if f.endswith(".luac")]
    for fp in files:
        st = LJState()
        try:
            txt = st.disasm_file(fp, os.path.basename(fp).encode())
            outp = fp[:-5] + ".dis.txt"
            open(outp, "w", encoding="utf-8").write(txt)
            print(f"OK {os.path.basename(fp)} -> lines={txt.count(chr(10))+1}")
        except Exception as e:
            print(f"FAIL {fp}: {e}")
        finally:
            st.close()
