# 7800 作为 IO：高层编排层设计与边界

> 2026-12-31 实装。目标：**用 7800 官方 MCP 的纯 JSON 结构化调用取代"聊天窗口截图 + OCR"读回**，
> 并参考 [qingxinzhu/MiniMCP](https://github.com/qingxinzhu/MiniMCP) 的「进程内 HTTP 桥 + 少量稳定工具」思路。

## 1. 为什么不能照搬 MiniMCP

| 项 | MiniMCP | 迷你世界 |
|---|---|---|
| 宿主 | Unity（Mono / IL2CPP） | 自研 C++ 引擎（Rainbow，`libSandboxGame.dll` 等） |
| 入进程方式 | BepInEx 5/6 插件 DLL 注入 | 无外部插件加载口：`libMiniPlugins.dll` 里的插件（LuaBindings / MiniShader / RenderDoc）全部编译内置 |
| 开放端口 | 插件自己在进程内起 HTTP（`127.0.0.1:18081`） | **客户端已自带进程内 HTTP MCP**：`http://127.0.0.1:7800/mcp`（uprefab-mcp，118 个工具） |
| MCP 桥 | `tools/mcp_bridge.py` 把 HTTP 端点包成 13 个稳定 MCP 工具 + `raw_request` 兜底 | 本项目新增 `minworld_mcp/official_bridge.py` + 9 个 `mw_7800_*` 工具 + `mw_official_mcp_call` 兜底 |

结论：MiniMCP 的"往游戏进程塞一个 HTTP 端口"在迷你世界不可复制（强行注入 DLL 属绕过反作弊，超出工程安全边界）；
但迷你世界的 7800 本身就是那个"进程内端口"，我们缺的只是**在其上收束出稳定的高层工具面**——这正是本层做的事。

## 2. 本层结构

```
AI 外壳（WorkBuddy / Claude Desktop / Cursor…）
        │  MCP stdio / streamable-http
        ▼
minworld_mcp/server.py  ── 61 个 MCP 工具（ToolAnnotations + 审计 + confirm 守卫）
        │
        ├─ mw_7800_*（9 个）→  minworld_mcp/official_bridge.py（高层编排、参数收敛、紧凑返回）
        │                              │  JSON over HTTP（urllib）
        │                              ▼
        │                    http://127.0.0.1:7800/mcp  （uprefab-mcp，118 个原始工具）
        │                              │
        │                              ▼
        │                    编辑器数据模型：资源 / 预制体(节点·组件·属性) / UI 工程 / 蓝图 / 脚本组件
        │
        └─ 旧通道（保留兼容，默认不再需要）：文件桥 Lua、输入小助手、FGUI
```

### 9 个稳定工具与底层映射

| MCP 工具 | action / 关键参数 | 底层 7800 工具 |
|---|---|---|
| `mw_7800_status` | — | `ping`、`mcp_status`、`tools/list` |
| `mw_7800_resources` | `list` / `get` / `scripts` | `list_map_resources`、`get_resource_info` |
| `mw_7800_prefabs` | `list` / `tree` / `nodes` / `node` / `components` / `schema` | `init_session`、`list_prefabs`、`get_prefab_tree`、`list_nodes`、`get_node`、`list_node_components`、`get_component_schema_for_node` |
| `mw_7800_node` | `add` / `set_props` / `remove`(confirm) | `add_node`、`set_node_props`、`remove_node` |
| `mw_7800_component` | `add` / `remove`(confirm) | `add_component`、`remove_component` |
| `mw_7800_property_set` | `component_name` `property_name` `value` | `set_property` |
| `mw_7800_ui` | `tree` / `node` / `add` / `set_props` / `set_prop` / `remove`(confirm) / `save` / `create` | `get_ui_tree`、`get_ui_node`、`add_ui_node`、`set_ui_node_props`、`set_ui_component_property`、`remove_ui_node`、`save_ui_project`、`create_ui_project` |
| `mw_7800_blueprints` | `list` / `place` | `list_blueprints`、`place_blueprint` |
| `mw_7800_script_set` | `code` `name` `uiid` … | `create_script_component` |

未封装的能力（AI 技能树、时间线、材质/特效/配置资产、验收、缩略图等）继续用 `mw_official_mcp_call(tool_name=..., arguments=...)` 直调，
等价于 MiniMCP 的 `raw_request` 兜底。

### 实装细节

- **会话自动登录**：预制体类工具先 `mcp_status`，`prefab_logged_on=false` 时自动 `init_session(owid)`。
  `owid`（地图 owner id，用于定位 `data/w<id>/scenetree/prefab`）优先取配置 `official_owid`，否则取数据目录下最近修改的 `w<数字>` 地图目录。
  `init_session` 的 skill 子会话失败时仍视为预制体登录成功（以 `mcp_status.prefab_logged_on` 为准）。
- **资源过滤**：列脚本要用 `asset_kind="script"`（小写）才完整返回；`asset_kind="SCRIPT"` 会被忽略并返回全量采样。
- **错误归一**：7800 的 `_is_error` 文本映射成 `OFFICIAL_MCP_OFFLINE` / `SESSION_UNAVAILABLE` / `NOT_FOUND` / `INVALID_PARAMS` / `TIMEOUT` / `OFFICIAL_TOOL_ERROR`，
  与项目既有 `error{code,message,outcome,retryable}` 契约一致。
- **删除类动作**：`remove` 分支未传 `confirm=true` 直接返回 `CONFIRM_REQUIRED`，不会触达 7800。
- **脚本写路径**：`mw_7800_script_set` / `mw_lua_run` 先做本地 Lua 5.1 语法校验（`luaparser`），再调 `create_script_component`；
  `uiid` 复用即原地更新并触发组件重启（真机实测 `runtime_started=true`、约 0.35 秒完成一次提交）。

## 3. 运行时 Lua 的读回边界（实测结论）

要让"Lua 执行结果"从游戏里回到 Python，需要一条 Lua 可写、7800 可读的介质。逐条排查结果：

| 候选介质 | 实测结果 | 结论 |
|---|---|---|
| 7800 直接读运行时值 | 118 个工具全部面向编辑器数据模型（资源/预制体/UI 工程/蓝图/脚本源码），无运行时查询工具；`resources/list`、`prompts/list` 均 `-32601` | ❌ |
| `Data` 变量（`Data:SetValue(varId, playerId, value)` 三参数） | 在编辑态 `run_and_edit` 下 `Data.Table:SetValue("mw_io_probe", nil, 1, "v", "HELLO")` 仍返回 `false`；`Data.Table:GetRows` 可读回表结构 | ❌（且 `varlib.vardata` 为加密 blob，落盘不可读） |
| 落盘存档 / 世界数据 | `varlib.vardata`、`roles/*.p`、`wglobal.fb`、`s_worldObject_edit.uprefab` 等均为加密/二进制 | ❌ |
| 其它端口 | 游戏进程仅监听 `127.0.0.1:7800` | ❌ |
| Lua 全局/对象 | `require` 为空壳、http/socket/cloud 全局为 nil、Player 的 `clip/mcp` 命中数为 0，仅 `json` 表可用 | ❌ |
| `Chat:SendSystemMsg` + 截图 OCR | 可用但上限约 16 ASCII 字符、易被过滤/误读、3~20 秒、非 100% 成功 | 已退役 |

因此本层的定位是：**读 → 7800 结构化查询；写 → 7800 改脚本/改数据然后由游戏自己执行**。
`mw_lua_run` 保留"提交并触发"的能力（用于让脚本做动作），但不再承诺返回值回读，也不再依赖截屏/OCR/窗口焦点。

---

## 后续（同日新增）：原生桥补齐 Lua 运行时读回

7800 的读回边界（只暴露编辑器数据模型）已由原生桥解决：`minworld_mcp/native/mw_bridge.dll`（随包资源） 通过「手动映射 + 劫持 UI 线程」进入游戏进程，
IAT hook 捕获 `lua_State*`，在 `127.0.0.1:7801` 上提供结构化 Lua 执行与完整结果回读。现在 `mw_lua_run` 优先走原生桥
（同步返回 `{"ok":true,"count":n,"results":[...],"via":"native_bridge"}`），桥不在线时自动回退本文描述的 7800 提交式。
详见 `docs/native_bridge.md`。
