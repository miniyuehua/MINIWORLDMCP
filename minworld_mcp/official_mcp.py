"""Client for MiniWorld's built-in local MCP server (http://127.0.0.1:7800/mcp by default).

Verified on real MiniWorld client:
- Exposes up to 118 official tools (`create_script_component`, `list_map_resources`, `create_prefab`, ...).
- `create_script_component` supports `code` (arbitrary Lua source override), `uiid` (explicit component id -> idempotent in-place update),
  `attach_to_world` (mount on world node + save world rule data), `run_env='run_and_edit'`, `run_in_editor`.
- Completely headless, bypasses Windows UIPI/admin restrictions because requests are plain HTTP JSON-RPC from the MCP process.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR, ensure_runtime_dirs, get_config, get_lua_script

DEFAULT_OFFICIAL_MCP_URL = "http://127.0.0.1:7800/mcp"
BRIDGE_COMPONENT_NAME = "MiniWorldMCP_Bridge"
BRIDGE_COMPONENT_CACHE = RUNTIME_DIR / "bridge_component.json"

# Tools that mutate/delete user assets require explicit confirmation when proxied generically
DESTRUCTIVE_OFFICIAL_PREFIXES = ("delete_", "remove_")
DESTRUCTIVE_OFFICIAL_NAMES = {"close_prefab", "close_ui_project"}


class OfficialMCPError(RuntimeError):
    def __init__(self, code: str, message: str, raw: Any = None):
        super().__init__(message)
        self.code = code
        self.raw = raw


class OfficialMCPClient:
    def __init__(self, url: str | None = None, timeout: float = 30.0):
        cfg = get_config()
        self.url = (url or cfg.get("official_mcp_url") or DEFAULT_OFFICIAL_MCP_URL).strip()
        self.timeout = timeout
        self._id = 0
        self._tools_cache: tuple[float, list[dict[str, Any]]] | None = None

    def rpc(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        req = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = json.loads(r.read().decode("utf-8"))
        except urllib.error.URLError as e:
            raise OfficialMCPError("OFFICIAL_MCP_OFFLINE", f"游戏内置官方 MCP（{self.url}）不可达: {e}") from e
        except Exception as e:
            raise OfficialMCPError("OFFICIAL_MCP_HTTP_ERROR", f"请求内置 MCP 失败: {type(e).__name__}: {e}") from e
        if raw.get("error"):
            err = raw["error"]
            raise OfficialMCPError("JSONRPC_ERROR", f"{err.get('code')}: {err.get('message')}", raw=raw)
        return raw.get("result") or {}

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        res = self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        content = res.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        parsed: Any = None
        if texts:
            joined = "\n".join(texts)
            try:
                parsed = json.loads(joined)
            except Exception:
                parsed = {"text": joined}
        else:
            parsed = res.get("structuredContent") or {}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        parsed.setdefault("_is_error", bool(res.get("isError", False)))
        return parsed

    def ping(self, timeout: float = 3.0) -> bool:
        try:
            r = self.call_tool("ping", {}, timeout=timeout)
            return r.get("pong") == "ok" or not r.get("_is_error")
        except Exception:
            return False

    def is_available(self) -> bool:
        return self.ping(timeout=2.0)

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"url": self.url, "reachable": False}
        try:
            out["ping"] = self.call_tool("ping", {}, timeout=3.0)
            out["reachable"] = True
            out["mcp_status"] = self.call_tool("mcp_status", {}, timeout=5.0)
        except OfficialMCPError as e:
            out["error"] = str(e)
            return out
        try:
            tools = self.list_tools()
            out["tools_count"] = len(tools)
            out["has_create_script_component"] = any(t.get("name") == "create_script_component" for t in tools)
        except Exception:
            pass
        return out

    def list_tools(self, force: bool = False) -> list[dict[str, Any]]:
        if not force and self._tools_cache and time.time() - self._tools_cache[0] < 60:
            return self._tools_cache[1]
        res = self.rpc("tools/list", {})
        tools = res.get("tools") or []
        self._tools_cache = (time.time(), tools)
        return tools

    def proxy_call(self, name: str, arguments: dict[str, Any] | None = None, confirm: bool = False, timeout: float = 60.0) -> dict[str, Any]:
        arguments = dict(arguments or {})
        if name.startswith(DESTRUCTIVE_OFFICIAL_PREFIXES) or name in DESTRUCTIVE_OFFICIAL_NAMES:
            if not confirm:
                return {
                    "ok": False, "success": False,
                    "error": {"code": "CONFIRM_REQUIRED", "message": f"内置工具 {name} 会删除或关闭资源，必须传 confirm=True 才能执行。", "retryable": False},
                }
            arguments.setdefault("confirm", True)
        out = self.call_tool(name, arguments, timeout=timeout)
        is_err = bool(out.get("_is_error") or out.get("ok") is False and out.get("error"))
        out.pop("_is_error", None)
        return {"ok": not is_err, "tool": name, "result": out}

    def find_script_component_id(self, name: str = BRIDGE_COMPONENT_NAME) -> str | None:
        # 1) local cache
        try:
            if BRIDGE_COMPONENT_CACHE.exists():
                data = json.loads(BRIDGE_COMPONENT_CACHE.read_text(encoding="utf-8"))
                cid = str(data.get("component_id") or "")
                if cid:
                    return cid
        except Exception:
            pass
        # 2) resource table lookup by exact name
        try:
            r = self.call_tool("list_map_resources", {"name": name, "limit": 20}, timeout=10.0)
            for item in r.get("resources") or []:
                if item.get("name") == name and item.get("assetType") == "SCRIPT":
                    return str(item.get("id") or item.get("uuid"))
        except Exception:
            pass
        return None

    def inject_bridge_script(
        self, code: str | None = None, name: str = BRIDGE_COMPONENT_NAME,
        attach_to_world: bool = True, run_in_editor: bool = True,
        run_env: str = "run_and_edit", open_editor: bool = False,
        uiid: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently create or update a Lua bridge script component and mount on world node."""
        script = code if code is not None else get_lua_script()
        use_uiid = uiid or self.find_script_component_id(name)
        args: dict[str, Any] = {
            "name": name, "display_name": name, "component_scope": "world",
            "attach_to_world": attach_to_world, "run_in_editor": run_in_editor,
            "run_env": run_env, "open_editor": open_editor, "code": script,
        }
        if use_uiid:
            args["uiid"] = use_uiid
        raw = self.call_tool("create_script_component", args, timeout=90.0)
        comp = raw.get("component") or {}
        cid = str(comp.get("id") or comp.get("uuid") or use_uiid or "")
        if cid:
            try:
                ensure_runtime_dirs()
                BRIDGE_COMPONENT_CACHE.write_text(json.dumps({"component_id": cid, "name": name, "updated_ts": time.time()}, indent=2), encoding="utf-8")
            except Exception:
                pass
        ok = bool(raw.get("custom_code_saved") and not raw.get("_is_error")) or bool(raw.get("resource_found"))
        return {
            "ok": ok, "component_id": cid, "component_name": name,
            "custom_code_saved": raw.get("custom_code_saved"), "attached_to_world": raw.get("attached_to_world"),
            "world_saved": raw.get("world_saved"), "run_env": raw.get("run_env"),
            "world_attach": raw.get("world_attach"), "script_chars": len(script),
            "reused_existing_uiid": bool(use_uiid),
            "note": "脚本源码已持久化写入地图并挂载世界节点。若当前地图运行会话早已启动，需重开/重新运行地图一次（或点脚本运行按钮）让新挂载的组件实例启动；之后每次地图加载都会自动启动 Lua 桥。",
        }
