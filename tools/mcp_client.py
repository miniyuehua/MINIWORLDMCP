# -*- coding: utf-8 -*-
"""通用 MCP stdio 命令行客户端（考试/调试两用，不含任何工作流提示）。

用法（每次调用独立起停服务器进程，状态经磁盘持久化）：
  python tools/mcp_client.py list                      # 列出全部工具及描述
  python tools/mcp_client.py call <tool> '<json-args>' # 调用工具，如
  python tools/mcp_client.py call mw_brief '{}'
  python tools/mcp_client.py call mw_plan '{"ops":[...],"mode":"dry_run"}'
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "server.py"  # 可移植 AI 外壳入口（任意 cwd 可启动）
PY = sys.executable


async def _run(args: argparse.Namespace) -> int:
    params = StdioServerParameters(command=PY, args=[str(SERVER)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            if args.command == "list":
                tools = await session.list_tools()
                for t in tools.tools:
                    desc = (t.description or "").strip().splitlines()
                    head = desc[0] if desc else ""
                    print(f"{t.name}: {head[:110]}")
                print(f"-- {len(tools.tools)} tools")
                return 0
            try:
                kwargs = json.loads(args.args or "{}")
            except json.JSONDecodeError as e:
                print(f"ARGS_JSON_ERROR: {e}", file=sys.stderr)
                return 2
            res = await session.call_tool(args.tool, kwargs)
            for c in res.content:
                if getattr(c, "type", "") == "text":
                    print(c.text)
                else:
                    print(f"[{getattr(c, 'type', '?')} content]")
            if getattr(res, "isError", False):
                return 1
            return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="MCP stdio client")
    ap.add_argument("command", choices=["list", "call"])
    ap.add_argument("tool", nargs="?", default=None)
    ap.add_argument("args", nargs="?", default=None,
                    help="JSON 对象字符串（单引号包裹防 shell 干扰）")
    ns = ap.parse_args()
    if ns.command == "call" and not ns.tool:
        ap.error("call 需要 <tool>")
    raise SystemExit(asyncio.run(_run(ns)))


if __name__ == "__main__":
    main()
