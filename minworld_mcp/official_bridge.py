"""7800 官方 MCP 之上的高层 IO 编排层（纯 JSON over HTTP，零截屏 / 零 OCR）。

背景
----
客户端自带进程内 MCP 服务 ``http://127.0.0.1:7800/mcp``（uprefab-mcp，118 个工具），
它已经是"游戏进程内的 HTTP 桥"——正是 qingxinzhu/MiniMCP 那种"往游戏进程里塞一个 HTTP 服务"的思路，
只是迷你世界用自研 C++ 引擎，无法加载 BepInEx 插件，所以 7800 就是现成的那个端口。

本模块把这 118 个原始工具收束成一组**稳定、语义化、结构化**的高层函数（对应 MiniMCP 的 13 个稳定工具），
让 AI 外壳不必背 118 个原始工具名即可完成"建/改/查"：资源、预制体、节点、组件、属性、UI 工程、蓝图、脚本。
所有返回都是 7800 的 JSON 结果，**不再依赖聊天窗口截图 + OCR 的读回链路**（该链路已退役）。

运行时 Lua 的边界
----------------
7800 只能读写**编辑器数据模型**（资源、预制体、UI 工程、蓝图…），**读不到 Lua 运行时内存/变量值**。
因此本层不提供"执行 Lua 并取回返回值"：``script_upsert``/``lua_run`` 只做 7800 提交（写脚本并触发执行），
返回的是 7800 的确认结构（runtime_started / world_saved / attached_to_world …），不回读脚本输出。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from .config import get_config
from .official_mcp import OfficialMCPClient, OfficialMCPError

RUNNER_UIID = "mw_mcp_runner"
RUNNER_NAME = "MiniWorldMCP_Runner"

DEFAULT_TIMEOUT = 45.0


# ---------------------------------------------------------------------------
# 错误与底层调用
# ---------------------------------------------------------------------------
def _err(code: str, message: str, retryable: bool = False, outcome: str = "failed") -> dict[str, Any]:
    return {
        "ok": False, "success": False,
        "error": {"code": code, "message": str(message), "outcome": outcome, "retryable": retryable},
    }


def _om(timeout: float = DEFAULT_TIMEOUT) -> OfficialMCPClient:
    return OfficialMCPClient(timeout=timeout)


def _call(om: OfficialMCPClient, name: str, args: dict[str, Any] | None = None,
          timeout: float | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """调用 7800 原始工具，返回 ``(result, error)``，二选一为 None。"""
    try:
        r = om.call_tool(name, args or {}, timeout=timeout or om.timeout)
    except OfficialMCPError as e:
        return None, _err(e.code, str(e), retryable=(e.code == "OFFICIAL_MCP_OFFLINE"))
    except Exception as e:  # noqa: BLE001
        return None, _err("OFFICIAL_MCP_ERROR", f"{type(e).__name__}: {e}")
    if r.get("_is_error"):
        raw_msg = r.get("error") or r.get("message") or r.get("text") or str(r)
        msg = str(raw_msg)
        low = msg.lower()
        if "not logged on" in low or "init_session" in low:
            code = "SESSION_UNAVAILABLE"
        elif "not found" in low or "no such" in low or "不存在" in msg:
            code = "NOT_FOUND"
        elif "required" in low or "invalid" in low or "expected" in low or "参数" in msg:
            code = "INVALID_PARAMS"
        elif "timeout" in low or "timed out" in low:
            code = "TIMEOUT"
        else:
            code = "OFFICIAL_TOOL_ERROR"
        return None, _err(code, msg, retryable=(code == "SESSION_UNAVAILABLE"))
    return r, None


def _clean(r: dict[str, Any]) -> dict[str, Any]:
    """去掉内部字段，作为最终结构化返回。"""
    out = dict(r)
    out.pop("_is_error", None)
    out["ok"] = True
    return out


# ---------------------------------------------------------------------------
# 会话（预制体管理器登录）
# ---------------------------------------------------------------------------
def owid_candidates(limit: int = 5) -> list[dict[str, Any]]:
    """列出数据目录下的地图目录 ``w<数字>``（按最近修改时间倒序），用于 owid 推断与排错。"""
    cfg = get_config()
    base = Path(str(cfg.get("game_data_dir") or ""))
    if not base.exists():
        return []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for p in entries:
        m = re.fullmatch(r"w(\d{6,})", p.name)
        if not (m and p.is_dir()):
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        out.append({"owid": int(m.group(1)), "mtime": round(mt, 3), "path": str(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:max(1, int(limit))]


def guess_owid() -> int | None:
    """推断当前地图 owid：配置 ``official_owid`` 优先，否则取数据目录下最近修改的 ``w<数字>`` 地图目录。"""
    cfg = get_config()
    explicit = cfg.get("official_owid")
    if explicit:
        try:
            return int(explicit)
        except (TypeError, ValueError):
            pass
    cands = owid_candidates(limit=1)
    return cands[0]["owid"] if cands else None


def ensure_session(om: OfficialMCPClient | None = None, owid: int | None = None,
                   retries: int = 2) -> tuple[OfficialMCPClient, dict[str, Any] | None]:
    """确保预制体管理器已登录（``init_session(owid)`` 幂等；skill 子会话失败不算整体失败）。

    ``owid`` 优先级：显式参数 > 配置 ``official_owid`` > 数据目录下最近修改的地图目录。
    首次 ``init_session`` 未登录时会短暂等待后重试，避免偶发超时直接失败。
    """
    om = om or _om()
    st, err = _call(om, "mcp_status", {}, timeout=8.0)
    if err:
        return om, err
    if st.get("prefab_logged_on"):
        return om, None
    target: int | None = None
    if owid:
        try:
            target = int(owid)
        except (TypeError, ValueError):
            target = None
    if not target:
        target = guess_owid()
    if not target:
        cands = owid_candidates(limit=5)
        hint = ("；候选：" + ", ".join(f"w{c['owid']}" for c in cands)) if cands else ""
        return om, _err("OWID_UNKNOWN",
                        "无法确定当前地图 owid：请传 owid 参数或在配置里设置 official_owid（地图目录名 w 后的数字）" + hint,
                        retryable=True)
    attempts = max(1, int(retries))
    detail: Any = None
    for attempt in range(attempts):
        init_res, init_err = _call(om, "init_session", {"owid": target}, timeout=40.0)
        st2, err2 = _call(om, "mcp_status", {}, timeout=8.0)
        if err2:
            return om, err2
        if st2.get("prefab_logged_on"):
            return om, None
        if init_err:
            e = init_err.get("error")
            detail = e.get("message") if isinstance(e, dict) else str(e)
        else:
            detail = (init_res or {}).get("error")
        if attempt + 1 < attempts:
            time.sleep(0.3)
    return om, _err("SESSION_UNAVAILABLE", f"init_session(owid={target}) 未能登录预制体管理器: {detail}",
                    retryable=True)


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------
def status() -> dict[str, Any]:
    """汇总 7800 健康状态、登录态、预制体会话与工具数量。"""
    om = _om(10.0)
    out: dict[str, Any] = {"url": om.url, "reachable": False}
    try:
        if not om.is_available():
            res = _err("OFFICIAL_MCP_OFFLINE", f"{om.url} 不可达：请确认客户端版本带 7800 官方 MCP 且已进入地图（大厅只监听不响应）。", retryable=True)
            res.update(out)
            return res
        out["reachable"] = True
        st, err = _call(om, "mcp_status", {}, timeout=8.0)
        if err:
            return err
        out.update({
            "uin": st.get("uin"),
            "prefab_mgr_ready": st.get("prefab_mgr_ready"),
            "prefab_logged_on": st.get("prefab_logged_on"),
            "project_mgr_ready": st.get("project_mgr_ready"),
            "libs": st.get("libs"),
            "skill_session": st.get("skill_session"),
            "owid_guess": guess_owid(),
            "owid_candidates": owid_candidates(limit=5),
        })
        try:
            out["tools_count"] = len(om.list_tools())
        except Exception:  # noqa: BLE001
            pass
        out["ok"] = True
        return out
    except Exception as e:  # noqa: BLE001
        return _err("OFFICIAL_MCP_ERROR", f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# 资源
# ---------------------------------------------------------------------------
def _compact_resource(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id") or item.get("uuid"),
        "name": item.get("name"),
        "assetType": item.get("assetType"),
        "firstClassifyString": item.get("firstClassifyString"),
        "secondClassifyString": item.get("secondClassifyString"),
        "uuid": item.get("uuid") or item.get("id"),
    }


def resources(action: str = "list", name: str = "", name_contains: str = "",
              asset_kind: str = "", uuid: str = "", include_file: bool = False,
              limit: int = 30) -> dict[str, Any]:
    """查询地图/资源库资源。

    - ``action="list"``：``list_map_resources``（支持 name / name_contains / asset_kind / limit），返回精简条目；
    - ``action="get"``：``get_resource_info``（uuid 必填，``include_file=True`` 时带 fileData）；
      ``action="scripts"``：只列 SCRIPT 资源（脚本组件）。
    """
    om = _om()
    if action == "get":
        if not uuid:
            return _err("INVALID_PARAMS", "action=get 需要 uuid")
        r, err = _call(om, "get_resource_info", {"uuid": uuid, "include_fileData": bool(include_file)})
        if err:
            return err
        return _clean(r)
    if action not in ("list", "scripts"):
        return _err("INVALID_PARAMS", "action 必须是 list / get / scripts")
    args: dict[str, Any] = {"limit": max(1, min(int(limit or 30), 200))}
    if name:
        args["name"] = name
    if name_contains:
        args["name_contains"] = name_contains
    if asset_kind:
        args["asset_kind"] = asset_kind
    if action == "scripts":
        args["asset_kind"] = "script"  # 7800 的小写 kind 过滤才完整列出脚本组件
    r, err = _call(om, "list_map_resources", args)
    if err:
        return err
    items = r.get("resources") or []
    if isinstance(items, dict):
        items = list(items.values())
    rows = [_compact_resource(x) for x in items if isinstance(x, dict)]
    if action == "scripts":
        rows = [x for x in rows if str(x.get("assetType") or "").upper() == "SCRIPT"]
    return {"ok": True, "total": r.get("total", len(rows)), "resources": rows, "raw_total": r.get("raw_total")}


# ---------------------------------------------------------------------------
# 预制体 / 节点 / 组件 / 属性
# ---------------------------------------------------------------------------
def prefabs(action: str = "list", uuid: str = "", prefab_uuid: str = "", node_uuid: str = "",
            component_name: str = "", owid: int | None = None) -> dict[str, Any]:
    """预制体只读查询（先自动 ``init_session``）。

    - ``action="list"``：``list_prefabs``
    - ``action="tree"``：``get_prefab_tree(uuid)`` 完整序列化树
    - ``action="nodes"``：``list_nodes(prefab_uuid)``
    - ``action="node"``：``get_node(prefab_uuid, node_uuid)``
    - ``action="components"``：``list_node_components(prefab_uuid, node_uuid)``
    - ``action="schema"``：``get_component_schema_for_node(prefab_uuid, node_uuid, component_name)``
    """
    om, err = ensure_session(owid=owid)
    if err:
        return err
    base: dict[str, Any] = {}
    if owid:
        base["owid"] = int(owid)
    if action == "list":
        r, err = _call(om, "list_prefabs", base)
        return err or _clean(r)
    if action == "tree":
        if not uuid:
            return _err("INVALID_PARAMS", "action=tree 需要 uuid")
        r, err = _call(om, "get_prefab_tree", {**base, "uuid": uuid})
        return err or _clean(r)
    if action == "nodes":
        if not prefab_uuid:
            return _err("INVALID_PARAMS", "action=nodes 需要 prefab_uuid")
        r, err = _call(om, "list_nodes", {**base, "prefab_uuid": prefab_uuid})
        return err or _clean(r)
    if action == "node":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=node 需要 prefab_uuid 与 node_uuid")
        r, err = _call(om, "get_node", {**base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid})
        return err or _clean(r)
    if action == "components":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=components 需要 prefab_uuid 与 node_uuid")
        r, err = _call(om, "list_node_components", {**base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid})
        return err or _clean(r)
    if action == "schema":
        if not (prefab_uuid and node_uuid and component_name):
            return _err("INVALID_PARAMS", "action=schema 需要 prefab_uuid、node_uuid、component_name")
        r, err = _call(om, "get_component_schema_for_node", {
            **base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid, "component_name": component_name})
        return err or _clean(r)
    return _err("INVALID_PARAMS", "action 必须是 list / tree / nodes / node / components / schema")


def node_edit(action: str, prefab_uuid: str = "", node_uuid: str = "", node_type: str = "",
              name: str = "", parent_uuid: str = "", active: bool | None = None,
              confirm: bool = False, owid: int | None = None) -> dict[str, Any]:
    """预制体节点编辑：``action=add|set_props|remove``。remove 属于破坏性操作，必须 ``confirm=True``。"""
    om, err = ensure_session(owid=owid)
    if err:
        return err
    base: dict[str, Any] = {}
    if owid:
        base["owid"] = int(owid)
    if action == "add":
        if not prefab_uuid:
            return _err("INVALID_PARAMS", "action=add 需要 prefab_uuid")
        args = {**base, "prefab_uuid": prefab_uuid}
        if node_type:
            args["node_type"] = node_type
        if name:
            args["name"] = name
        if parent_uuid:
            args["parent_uuid"] = parent_uuid
        r, err = _call(om, "add_node", args)
        return err or _clean(r)
    if action == "set_props":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=set_props 需要 prefab_uuid 与 node_uuid")
        if name == "" and active is None:
            return _err("INVALID_PARAMS", "action=set_props 至少要给 name 或 active 之一")
        args = {**base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid}
        if name != "":
            args["name"] = name
        if active is not None:
            args["active"] = bool(active)
        r, err = _call(om, "set_node_props", args)
        return err or _clean(r)
    if action == "remove":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=remove 需要 prefab_uuid 与 node_uuid")
        if not confirm:
            return _err("CONFIRM_REQUIRED", "remove 会删除节点及其子树，确认后传 confirm=true。")
        r, err = _call(om, "remove_node", {
            **base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid, "confirm": True})
        return err or _clean(r)
    return _err("INVALID_PARAMS", "action 必须是 add / set_props / remove")


def component_edit(action: str, prefab_uuid: str = "", node_uuid: str = "",
                   component_name: str = "", confirm: bool = False,
                   owid: int | None = None) -> dict[str, Any]:
    """节点组件编辑：``action=add|remove``。remove 必须 ``confirm=True``。"""
    om, err = ensure_session(owid=owid)
    if err:
        return err
    base: dict[str, Any] = {}
    if owid:
        base["owid"] = int(owid)
    if not component_name:
        return _err("INVALID_PARAMS", "需要 component_name")
    if action == "add":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=add 需要 prefab_uuid 与 node_uuid")
        r, err = _call(om, "add_component", {
            **base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid, "component_name": component_name})
        return err or _clean(r)
    if action == "remove":
        if not (prefab_uuid and node_uuid):
            return _err("INVALID_PARAMS", "action=remove 需要 prefab_uuid 与 node_uuid")
        if not confirm:
            return _err("CONFIRM_REQUIRED", "remove 会移除组件及其数据，确认后传 confirm=true。")
        r, err = _call(om, "remove_component", {
            **base, "prefab_uuid": prefab_uuid, "node_uuid": node_uuid,
            "component_name": component_name, "confirm": True})
        return err or _clean(r)
    return _err("INVALID_PARAMS", "action 必须是 add / remove")


def property_set(prefab_uuid: str, node_uuid: str, component_name: str,
                 property_name: str, value: Any, owid: int | None = None) -> dict[str, Any]:
    """设置组件属性（``set_property``，值的格式取决于 SceneData 类型）。"""
    om, err = ensure_session(owid=owid)
    if err:
        return err
    args: dict[str, Any] = {
        "prefab_uuid": prefab_uuid, "node_uuid": node_uuid,
        "component_name": component_name, "property_name": property_name, "value": value,
    }
    if owid:
        args["owid"] = int(owid)
    r, err = _call(om, "set_property", args)
    return err or _clean(r)


def transform_set(prefab_uuid: str, node_uuid: str, position: list[float] | None = None,
                  rotation: list[float] | None = None, scale: list[float] | None = None,
                  owid: int | None = None) -> dict[str, Any]:
    """设置节点 position / rotation / scale（``set_transform``，至少给一项）。"""
    if position is None and rotation is None and scale is None:
        return _err("INVALID_PARAMS", "至少要给 position / rotation / scale 之一")
    om, err = ensure_session(owid=owid)
    if err:
        return err
    args: dict[str, Any] = {"prefab_uuid": prefab_uuid, "node_uuid": node_uuid}
    if position is not None:
        args["position"] = list(position)
    if rotation is not None:
        args["rotation"] = list(rotation)
    if scale is not None:
        args["scale"] = list(scale)
    if owid:
        args["owid"] = int(owid)
    r, err = _call(om, "set_transform", args)
    return err or _clean(r)


# ---------------------------------------------------------------------------
# UI 工程
# ---------------------------------------------------------------------------
def ui(action: str, uiid: str = "", node_id: str = "", ui_type: str = "", name: str = "",
       parent_id: str = "", attrs: dict[str, Any] | None = None, props: dict[str, Any] | None = None,
       prop: str = "", value: Any = None, confirm: bool = False,
       keep_open: bool = False) -> dict[str, Any]:
    """UI 工程操作（``get_ui_tree`` / ``add_ui_node`` / ``set_ui_node_props`` / ``set_ui_component_property`` / ``remove_ui_node`` / ``save_ui_project`` / ``create_ui_project``）。"""
    om = _om()
    if action == "tree":
        if not uiid:
            return _err("INVALID_PARAMS", "action=tree 需要 uiid")
        r, err = _call(om, "get_ui_tree", {"uiid": uiid})
        return err or _clean(r)
    if action == "node":
        if not (uiid and node_id):
            return _err("INVALID_PARAMS", "action=node 需要 uiid 与 node_id")
        r, err = _call(om, "get_ui_node", {"uiid": uiid, "node_id": node_id})
        return err or _clean(r)
    if action == "add":
        if not (uiid and ui_type):
            return _err("INVALID_PARAMS", "action=add 需要 uiid 与 ui_type")
        args: dict[str, Any] = {"uiid": uiid, "ui_type": ui_type}
        if name:
            args["name"] = name
        if parent_id:
            args["parent_id"] = parent_id
        if attrs:
            args["attrs"] = attrs
        r, err = _call(om, "add_ui_node", args)
        return err or _clean(r)
    if action == "set_props":
        if not (uiid and node_id and props):
            return _err("INVALID_PARAMS", "action=set_props 需要 uiid、node_id 与 props")
        r, err = _call(om, "set_ui_node_props", {"uiid": uiid, "node_id": node_id, "props": props})
        return err or _clean(r)
    if action == "set_prop":
        if not (uiid and node_id and prop):
            return _err("INVALID_PARAMS", "action=set_prop 需要 uiid、node_id 与 prop（如 text / fontSize / color / resId）")
        r, err = _call(om, "set_ui_component_property", {
            "uiid": uiid, "node_id": node_id, "property": prop, "value": value})
        return err or _clean(r)
    if action == "remove":
        if not (uiid and node_id):
            return _err("INVALID_PARAMS", "action=remove 需要 uiid 与 node_id")
        if not confirm:
            return _err("CONFIRM_REQUIRED", "remove 会删除 UI 节点及其子树，确认后传 confirm=true。")
        r, err = _call(om, "remove_ui_node", {"uiid": uiid, "node_id": node_id, "confirm": True})
        return err or _clean(r)
    if action == "save":
        if not uiid:
            return _err("INVALID_PARAMS", "action=save 需要 uiid")
        r, err = _call(om, "save_ui_project", {"uiid": uiid})
        return err or _clean(r)
    if action == "create":
        args = {}
        if name:
            args["name"] = name
        args["keep_open"] = bool(keep_open)
        r, err = _call(om, "create_ui_project", args, timeout=60.0)
        return err or _clean(r)
    return _err("INVALID_PARAMS", "action 必须是 tree / node / add / set_props / set_prop / remove / save / create")


# ---------------------------------------------------------------------------
# 蓝图
# ---------------------------------------------------------------------------
_BLUEPRINT_LIST_KEYS = ("name", "name_contains", "name_prefix", "key", "key_prefix", "type", "blueprint_type", "limit")


def blueprint(action: str = "list", key: str = "", name: str = "", name_contains: str = "",
              x: int | None = None, y: int | None = None, z: int | None = None,
              rotate: int | None = None, replace_all: bool = False,
              params: dict[str, Any] | None = None) -> dict[str, Any]:
    """蓝图：``action=list``（``list_blueprints``）或 ``action=place``（``place_blueprint``）。"""
    om = _om()
    if action == "list":
        args: dict[str, Any] = {}
        if params:
            args.update({k: v for k, v in params.items() if k in _BLUEPRINT_LIST_KEYS})
        if name:
            args.setdefault("name", name)
        if name_contains:
            args.setdefault("name_contains", name_contains)
        if key:
            args.setdefault("key", key)
        r, err = _call(om, "list_blueprints", args)
        return err or _clean(r)
    if action == "place":
        args = dict(params or {})
        if key:
            args.setdefault("key", key)
        if name:
            args.setdefault("name", name)
        if name_contains:
            args.setdefault("name_contains", name_contains)
        for k, v in (("x", x), ("y", y), ("z", z), ("rotate", rotate)):
            if v is not None:
                args.setdefault(k, int(v))
        if replace_all:
            args.setdefault("replaceAll", True)
        r, err = _call(om, "place_blueprint", args, timeout=90.0)
        return err or _clean(r)
    return _err("INVALID_PARAMS", "action 必须是 list / place")


# ---------------------------------------------------------------------------
# 脚本（Lua 写路径）与语法校验
# ---------------------------------------------------------------------------
def validate_lua(code: str, snippet: bool = False) -> tuple[bool, str]:
    """用本地 luaparser 做 Lua 5.1 语法校验（未安装 luaparser 时跳过）。返回 ``(ok, message)``。

    ``snippet=True`` 校验的是函数体片段（如 ``return 1+1``）；默认按完整脚本文件校验。
    """
    try:
        from luaparser import ast
    except Exception:  # noqa: BLE001
        return True, ""
    if not code or not str(code).strip():
        return False, "脚本代码为空"
    wrapped = ("local __function__ = function()\n" + code + "\nend") if snippet else code
    try:
        ast.parse(wrapped)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc).splitlines()[0][:200]
    return True, ""


def _find_script_id(om: OfficialMCPClient, name: str) -> str | None:
    r, err = _call(om, "list_map_resources", {"name": name, "limit": 20}, timeout=15.0)
    if err or not r:
        return None
    items = r.get("resources") or []
    if isinstance(items, dict):
        items = list(items.values())
    for it in items:
        if isinstance(it, dict) and it.get("name") == name and str(it.get("assetType") or "").upper() == "SCRIPT":
            return str(it.get("id") or it.get("uuid") or "") or None
    return None


def script_upsert(code: str, name: str = RUNNER_NAME, uiid: str = "",
                  attach_to_world: bool = True, run_in_editor: bool = True,
                  run_env: str = "run_and_edit", open_editor: bool = False,
                  display_name: str = "", component_scope: str = "world",
                  validate: bool = True) -> dict[str, Any]:
    """通过 ``create_script_component`` 写入/原地更新一个脚本组件（纯 7800 IO）。

    ``uiid`` 非空则原地更新（游戏会重启该组件并执行 OnStart）；为空时按 ``name`` 查找同名脚本，
    找到则复用其 id，找不到则新建。返回 7800 的确认结构，**不包含脚本运行结果**。
    """
    if validate:
        ok, msg = validate_lua(code)
        if not ok:
            return _err("LUA_SYNTAX", msg)
    om = _om(60.0)
    use_uiid = (uiid or "").strip()
    reused = bool(use_uiid)
    if not use_uiid and name:
        found = _find_script_id(om, name)
        if found:
            use_uiid = found
            reused = True
    args: dict[str, Any] = {
        "name": name, "display_name": display_name or name,
        "component_scope": component_scope,
        "attach_to_world": bool(attach_to_world),
        "run_in_editor": bool(run_in_editor),
        "run_env": run_env, "open_editor": bool(open_editor),
        "code": code,
    }
    if use_uiid:
        args["uiid"] = use_uiid
    t0 = time.monotonic()
    r, err = _call(om, "create_script_component", args, timeout=90.0)
    if err:
        return err
    comp = r.get("component") or {}
    return {
        "ok": True,
        "uiid": use_uiid or comp.get("uiid") or comp.get("id") or "",
        "reused_existing": reused,
        "runtime_started": bool(r.get("runtime_started")),
        "world_saved": bool(r.get("world_saved")),
        "attached_to_world": bool(r.get("attached_to_world")),
        "resource_found": bool(r.get("resource_found")),
        "run_env": r.get("run_env", run_env),
        "code_chars": len(code),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "note": "已通过 7800 create_script_component 写入并触发；7800 不提供脚本运行结果回读。",
    }


_LUA_SNIPPET_TEMPLATE = """local Script = {}
function Script:OnStart()
  local ok, res = pcall(function()
__CODE__
  end)
end
Script.openFnArgs = {}
return Script
"""


def lua_run(code: str, uiid: str = RUNNER_UIID, name: str = RUNNER_NAME,
            run_env: str = "run_and_edit", validate: bool = True) -> dict[str, Any]:
    """在编辑态地图里提交一段 Lua 片段并触发执行（固定 runner 组件，纯 7800 提交，无截屏 / 无 OCR）。

    ``code`` 是任意 Lua 语句片段，会被包进组件模板的 ``pcall(function() ... end)`` 在 ``OnStart`` 中执行；
    只返回 7800 的提交确认（runtime_started 等），不回读任何值。
    """
    if validate:
        ok, msg = validate_lua(code, snippet=True)
        if not ok:
            return _err("LUA_SYNTAX", msg)
    full = _LUA_SNIPPET_TEMPLATE.replace("__CODE__", code)
    res = script_upsert(code=full, name=name, uiid=uiid, attach_to_world=True,
                        run_in_editor=True, run_env=run_env, validate=False)
    if res.get("ok"):
        res["execution"] = "submitted_via_7800"
        res["readback"] = "none"
    return res
