# -*- coding: utf-8 -*-
"""最小复现：FastMCP stdio + 大 structuredContent 是否在 Windows 上丢响应。
用 raw JSON-RPC 客户端调用 echo_kb(kb)，payload 从小到大扫描。"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MIN_SERVER = REPO / "tools" / "_min_big_server.py"
PY = sys.executable
T0 = time.perf_counter()


def run_probe(kb: float) -> str:
    proc = subprocess.Popen(
        [PY, str(MIN_SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", cwd=str(REPO),
    )
    out = {}
    def reader():
        for line in proc.stdout:
            try:
                m = json.loads(line)
                if m.get("id") in (1, 2, 3):
                    out[m["id"]] = line
            except Exception:
                pass
    threading.Thread(target=reader, daemon=True).start()

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "d", "version": "0"}}})
    t_init = time.perf_counter()
    for _ in range(120):
        if 1 in out:
            break
        time.sleep(0.05)
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
          "params": {"name": "echo_kb", "arguments": {"kb": kb}}})
    t_call = time.perf_counter()
    resp_line = None
    for _ in range(100):   # 最多 5s
        if 2 in out:
            resp_line = out[2]
            break
        time.sleep(0.05)
    dt = (time.perf_counter() - t_call) * 1000
    proc.kill()
    if resp_line is None:
        return f"kb={kb:6.1f} -> NO RESP in 5s (alive={proc.poll() is None})"
    size = len(out[2])
    return f"kb={kb:6.1f} -> resp {size}B in {dt:.0f}ms"


for kb in [0.1, 0.5, 1, 2, 3, 4, 5, 6, 7, 8, 16, 32]:
    print(f"[{time.perf_counter()-T0:6.1f}s] {run_probe(kb)}")
