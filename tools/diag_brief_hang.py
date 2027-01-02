# -*- coding: utf-8 -*-
"""mw_brief 挂死分层诊断 v2：线程读 stdout（避免 readline 阻塞），对比 mw_ping / mw_brief。"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "server.py"
PY = sys.executable

T0 = time.perf_counter()
lines_in = []          # (tag, ts, line)
read_dead = threading.Event()


def reader(proc):
    for line in proc.stdout:
        lines_in.append((time.perf_counter() - T0, line))
    read_dead.set()   # EOF


def send(proc, obj):
    line = json.dumps(obj, ensure_ascii=False)
    proc.stdin.write(line + "\n")
    proc.stdin.flush()
    print(f"[{time.perf_counter()-T0:7.3f}s] -> sent id={obj.get('id')} {obj.get('method','(call)')}")


def wait_line(pred, timeout):
    deadline = time.perf_counter() + timeout
    n0 = len(lines_in)
    while time.perf_counter() < deadline:
        for ts, line in lines_in[n0:]:
            if pred(line):
                return ts, line
        if read_dead.is_set():
            print(f"[{time.perf_counter()-T0:7.3f}s] !! stdout EOF")
            return None, None
        time.sleep(0.05)
    return None, None


proc = subprocess.Popen(
    [PY, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    stderr=subprocess.PIPE, text=True, encoding="utf-8", cwd=str(REPO),
)
print(f"[{time.perf_counter()-T0:7.3f}s] server pid={proc.pid}")
threading.Thread(target=reader, args=(proc,), daemon=True).start()

send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "diag", "version": "0"}}})
ts, line = wait_line(lambda l: '"id":1' in l, 30)
print(f"[{ts:7.3f}s] <- init: {len(line)}B" if line else "!! init NO RESP")

send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

for tid, name, args in [(2, "mw_ping", {}), (3, "mw_brief", {})]:
    send(proc, {"jsonrpc": "2.0", "id": tid, "method": "tools/call",
                "params": {"name": name, "arguments": args}})
    ts, line = wait_line(lambda l, tid=tid: f'"id":{tid}' in l, 25)
    if line:
        print(f"[{ts:7.3f}s] <- {name}: {len(line)}B head={line[:100]!r}")
    else:
        print(f"[{time.perf_counter()-T0:7.3f}s] !! {name}: NO RESP in 25s (alive={proc.poll() is None})")

print(f"[{time.perf_counter()-T0:7.3f}s] diag end, killing")
proc.kill()
err = proc.stderr.read()
print(f"--- stderr ({len(err)}B) ---")
print(err[-3000:] if err else "(empty)")
