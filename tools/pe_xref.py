import struct, re, bisect, sys

class PE:
    def __init__(self, path):
        self.path = path
        self.data = open(path, "rb").read()
        d = self.data
        peoff = struct.unpack_from("<I", d, 0x3c)[0]
        nsec = struct.unpack_from("<H", d, peoff+6)[0]
        optsz = struct.unpack_from("<H", d, peoff+20)[0]
        sb = peoff+24+optsz
        self.secs = []
        for i in range(nsec):
            nm, vs, va, rs, rp = struct.unpack_from("<8sIIII", d, sb+40*i)
            self.secs.append((nm.rstrip(b"\0").decode(), va, vs, rp, rs))
        self.funcs = []
        for nm, va, vs, rp, rs in self.secs:
            if nm == ".pdata":
                for i in range(0, rs-11, 12):
                    s, e, u = struct.unpack_from("<III", d, rp+i)
                    if s == 0: break
                    self.funcs.append((s, e))
        self.funcs.sort()
        self.starts = [f[0] for f in self.funcs]
        t = [s for s in self.secs if s[0] == ".text"][0]
        self.tva, self.tdata = t[1], d[t[3]:t[3]+t[4]]

    def r2o(self, r):
        for nm, va, vs, rp, rs in self.secs:
            if va <= r < va + max(vs, rs):
                return rp + (r - va)
        return None

    def find_fn(self, rva):
        i = bisect.bisect_right(self.starts, rva) - 1
        if i >= 0 and rva < self.funcs[i][1]:
            return self.funcs[i]
        return (rva, rva)

    def find_strings(self, needle):
        out = []
        pos = 0
        d = self.data
        while True:
            i = d.find(needle, pos)
            if i < 0: break
            for nm, va, vs, rp, rs in self.secs:
                if rp <= i < rp+rs:
                    rva = va + (i - rp)
                    s0 = d.rfind(b"\x00", max(0, i-120), i) + 1
                    e0 = d.find(b"\x00", i, i+200)
                    s = d[s0:e0 if e0 > 0 else i+len(needle)]
                    if len(s) < 160 and all(32 <= c < 127 for c in s):
                        out.append((rva, s.decode()))
                    break
            pos = i + 1
        return out

    def lea_refs_to(self, targets):
        tset = set(targets)
        res = []
        for m in re.finditer(rb"(?=[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d].{4})", self.tdata, re.S):
            off = m.start()
            disp = struct.unpack_from("<i", self.tdata, off+3)[0]
            rva = self.tva + off
            tgt = rva + 7 + disp
            if tgt in tset:
                res.append((rva, tgt, self.find_fn(rva)))
        return res

    def call_refs_to(self, targets):
        tset = set(targets)
        res = []
        for m in re.finditer(rb"(?=\xe8.{4})", self.tdata, re.S):
            off = m.start()
            disp = struct.unpack_from("<i", self.tdata, off+1)[0]
            rva = self.tva + off
            tgt = rva + 5 + disp
            if tgt in tset:
                res.append((rva, tgt, self.find_fn(rva)))
        return res

if __name__ == "__main__":
    import os
    game_dir = os.environ.get("MW_GAME_INSTALL_DIR", "")
    dll_path = sys.argv[1] if len(sys.argv) > 1 else (os.path.join(game_dir, "libSandboxGame.dll") if game_dir else "")
    if not dll_path or not os.path.exists(dll_path):
        raise SystemExit("Pass libSandboxGame.dll path as argv[1] or set MW_GAME_INSTALL_DIR")
    pe = PE(dll_path)
    for nd in [b".assetpacket", b"LoadAssetPacket", b"MakeAssetPacket", b"assetpacket"]:
        ss = pe.find_strings(nd)
        print("== strings for", nd, len(ss))
        targs = []
        for r, s in ss[:40]:
            print(" ", hex(r), repr(s))
            targs.append(r)
        if targs:
            refs = pe.lea_refs_to(targs)
            for rva, tgt, fn in refs[:60]:
                print(f"    LEA @ {hex(rva)} in fn {hex(fn[0])}-{hex(fn[1])} -> {hex(tgt)}")
    # LoadAssetPacket known RVAs callers
    refs = pe.call_refs_to([0x2b240c0, 0x2b20ad0])
    print("== callers of 0x2b240c0 / 0x2b20ad0:", [(hex(a), hex(b), (hex(c[0]), hex(c[1]))) for a,b,c in refs[:40]])
