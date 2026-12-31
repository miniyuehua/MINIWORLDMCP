"""Allow ``python -m minworld_mcp`` (same flags as the repo-root ``server.py``)."""
from __future__ import annotations

import argparse


def main() -> None:
    from .server import main as run_server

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
