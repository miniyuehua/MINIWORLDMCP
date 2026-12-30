"""Entry point for MiniWorld MCP Server.

Default transport is stdio (for inserting into MCP-capable AI shells):
    .venv/Scripts/python.exe server.py

HTTP transport (for web-based / remote AI shells):
    .venv/Scripts/python.exe server.py --transport streamable-http --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 确保无论从哪个工作目录启动（AI 外壳 cwd 不可控）都能 import 本地包
sys.path.insert(0, str(Path(__file__).resolve().parent))

from minworld_mcp.server import main as run_server


def main() -> None:
    parser = argparse.ArgumentParser(description="MiniWorld MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="MCP transport (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=8765, help="HTTP bind port")
    parser.add_argument("--token", default=None, help="Bearer token for HTTP transport (or env MW_MCP_HTTP_TOKEN)")
    args = parser.parse_args()
    run_server(transport=args.transport, host=args.host, port=args.port, token=args.token)


if __name__ == "__main__":
    main()
