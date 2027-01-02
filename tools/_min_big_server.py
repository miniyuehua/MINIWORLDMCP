# -*- coding: utf-8 -*-
"""最小 FastMCP server：echo_kb(kb) 返回约 kb KB 的 structuredContent。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("min-big")


@mcp.tool()
def echo_kb(kb: float = 1.0) -> dict:
    """Return a dict whose JSON size is about kb KB."""
    n = int(kb * 1024 / 10)
    return {"ok": True, "pad": "x" * n * 10}


if __name__ == "__main__":
    mcp.run(transport="stdio")
