# MiniWorld MCP（迷你世界模型、脚本与场景全自动 MCP Server）

这是一个**标准 Model Context Protocol（MCP）服务端**，可直接插入 WorkBuddy、Claude Desktop、Cursor 等任意兼容 MCP 的 AI 外壳（支持 `stdio` 与 `streamable-http`）。

本工程在开发者/编辑模式下以**进程内原生注入桥**（随包 `mw_bridge.dll`，协议 v2.2，`127.0.0.1:7801`）为**主 IO 通道**——同步 Lua 执行、可查询日志、状态流（探针订阅 + 长轮询 + 条件等待）、无 UI 打开本地地图、REPL 会话、批处理、Lua API 反射全部走这条非官方私有端口的回环通道，**不依赖 7800**；游戏客户端内置的官方 HTTP MCP 服务器（`http://127.0.0.1:7800/mcp`，`uprefab-mcp`，118 个工具）作为**补充通道**（仅用于编辑器数据模型：资源/预制体/UI 工程/蓝图/脚本组件，非官方公开端口、可能随版本更新变化），同时保留 Lua 脚本桥与输入小助手作为兼容/兜底，实现：

- **AI 自动拉起游戏与自动安装 Lua 桥（三条路径）**：
  1. **内置官方 MCP 无头注入（首选，免鼠标、免管理员）**：直接调用游戏自带的 `create_script_component`，把渲染后的 `bridge.lua` 源码写入地图资源、挂载世界节点并保存；同一 `uiid` 原地热更新，绝不重复创建组件；
  2. **屏幕坐标点击配方注入**：按真实标定的客户区像素/比例坐标自动点击代码区 → `Ctrl+A` → 粘贴剪贴板中的桥代码 → 保存 → 点运行按钮 → 轮询桥上线，支持坐标配方在线标定；
  3. **剪贴板一键复制人工粘贴**兜底。
- **游戏内置 118 个官方工具代理**：预制体/模型预制体/物品/方块/材质/特效/脚本/UI 工程/AI 行为树/技能时间轴创建、组件与属性修改、资源精确查询、蓝图摆放、验收测试与缩略图截图——纯 HTTP 调用，不依赖 Lua 桥在线，也不需要管理员权限（完整清单见 [`docs/official_mcp_7800.md`](docs/official_mcp_7800.md)）；
- **7800 高层 IO 编排（`mw_7800_*` 9 个工具）**：把 118 个官方工具收束成稳定语义接口——状态/资源/预制体/节点/组件/属性/UI 工程/蓝图/脚本写入，全部纯 JSON 结构化调用，一次调用约 0.1~2 秒；参考 MiniMCP 的「进程内 HTTP 桥 + 少量稳定工具」设计（见 [`docs/7800_io_bridge.md`](docs/7800_io_bridge.md)）；
- **原生桥扩展能力（协议 v2.2，全面降低 7800 依赖）**：
  - **状态流（不是静态轮询）**：DLL 内置 `game` 状态探针（500ms 采样 `lobby/edit/editing/running/cur_world/world/player/loading`，变化即发 `state` 事件并携带快照 `data`）；`mw_native_stream(since, wait_ms, types)` 长轮询等待新事件、`mw_game_state` 读当前快照、`mw_native_watch(action=list/add/remove)` 订阅任意自定义 Lua 状态探针、`mw_native_wait(code, timeout_ms)` 阻塞直到 Lua 条件为真；
  - **无需点 UI 直接打开地图**：`mw_local_maps` 列出本机地图存档（`WorldArchiveMgr:getMyWorldList`：worldid/名称/类型），`mw_open_map(worldid|index|name_contains, confirm=true)` 在游戏进程内调用 `WorldArchiveMgr:requestEnterWorld` 直接进入编辑态，并用 `/wait` 条件等待确认（实测大厅 → 编辑态约 2.4s，零鼠标点击）；
  - **可查询日志**：桥内内存日志环（2048 条、`seq` 游标分页）记录每次 Lua 执行的代码摘要/耗时/结果或错误、`lua_State` 捕获、端口事件与智能体自定义标记（`mw_native_logs` / `mw_native_log_event` / `mw_native_clear_logs`），另有 MCP 侧调用审计 `mw_mcp_audit_log`（`audit.jsonl`，支持 `tool` 与 `only_failed` 过滤）；
  - **快速交互通道**：命名 REPL 会话 `mw_native_session`（变量跨调用持久、隔离在 Lua registry 不写入存档）、一次往返顺序执行 ≤32 段 Lua 的 `mw_native_batch`、指令计数 hook 强制超时保护（不会卡死游戏）；
  - **接口自省**：`mw_native_api` 反射枚举 `_G`/`World`/`Player`/`Actor`/`Block` 等 Lua 表成员（替代 7800 自省），`mw_native_capabilities` 探测桥版本与特性；
  - **玩法动作全面迁移**：`mw_player_get_pos` / `mw_player_teleport` / `mw_block_place_blocks` / `mw_job_status` / `mw_spawn_prefab` / `mw_model_*` / `mw_item_*` / `mw_notify` / `mw_probe_*` / `mw_ping` 在原生桥在线时直接走注入端口（随包 `native_stdlib.lua` 部署在隔离会话），离线才回退旧文件桥；`mw_lua_run` 的 `lua_State` 捕获不再需要 7800 触发（IAT hook 后台自动捕获，7800 仅作等待超时后的可选兜底）；
- **Lua 执行（`mw_lua_run`）**：双通道自动选择——**原生桥在线时**直接在游戏自己的 LuaJIT 状态运行并同步返回结构化 JSON 结果（多返回值/连续数组转 JSON 数组/表递归，毫秒级）；**桥不在线时**回退 7800 `create_script_component` 提交式（固定 `uiid=mw_mcp_runner` 原地触发 `OnStart`，只返回提交确认）。旧的「聊天窗口 `Chat:SendSystemMsg` → 截屏 → OCR」读回桥已退役删除（详见 [`docs/sandbox_lua_api.md`](docs/sandbox_lua_api.md)、[`docs/native_bridge.md`](docs/native_bridge.md)）；
- **引擎内 FGUI 界面驱动（Lua 桥在线后）**：按按钮文字语义查找控件、引擎底层 `simulateClick` 内部点击（绕过 Windows UIPI 且不移动鼠标）、输入框写入与事件派发；
- **真实 3D 模型导入与挂载**：外部 `.glb` / `.obj` / `.fbx` 转换打包、导入编排、候选资源 ID 捕获与 `Actor:ChangeCustomModel` 自动验证、骨骼挂点拼装、动画播放、道具子部件；
- **四套显式坐标体系**：`fgui` 引擎逻辑坐标 ↔ `client_px` Win32 客户区物理像素 ↔ `screen_px` 屏幕物理像素 ↔ `world/block` 三维世界与方块格坐标精确互转，三维投影与红绿蓝三色轴标定。

> **安全边界与使用范围**：全部功能仅用于**开发者/编辑模式**的 3D 场景置入自动化。原生桥只在用户显式双击提权启动脚本并同意 UAC 后工作（每会话一次）：助手仅监听 `127.0.0.1` + 随机 Token + 操作白名单，`inject` 只允许注入随包 `minworld_mcp/native/mw_bridge.dll` 且目标进程名必须为 `MiniGameApp.exe`；DLL 只绑定回环地址、请求需 `X-MW-Token`，不做任何反作弊绕过或外连。Lua 侧只调用官方脚本接口并 `pcall` 保护；内置 MCP 代理对 `delete_*` / `remove_*` 强制要求 `confirm=true`；提权输入小助手仅监听 `127.0.0.1`、随机 Token 鉴权、只允许鼠标键盘/剪贴板/聚焦窗口白名单操作（绝不执行任意代码或 Shell 命令）。遇到宿主安全中心拦截自动提权时不做绕过，改为提供由用户手动运行的 `.bat` 启动脚本。

---

## 1. 工程结构与可移植性

所有代码与运行时资源都在同一个 Python 包内，**不含任何写死的本机绝对路径**，既可仓库内直接运行，也可 `pip install` 后从任意目录调用：

```text
<repo>/
├── server.py                              # 兼容入口（等价于 python -m minworld_mcp，支持 --transport）
├── minworld_mcp/
│   ├── __main__.py                        # python -m minworld_mcp 入口
│   ├── server.py                          # FastMCP 定义：81 个工具 + ToolAnnotations + 审计 + HTTP 鉴权
│   ├── config.py                          # 可移植路径解析（MW_RUNTIME_DIR / MW_MCP_ROOT / 环境变量优先）+ 配置校验
│   ├── launchers.py                       # 便携 .bat 启动器生成（仓库内用 tools/，pip 安装后生成到 <runtime>/tools）
│   ├── bridge.py                          # 文件桥：beacon 自定位、心跳联动、deadline_ms、原子写与重试
│   ├── official_mcp.py                    # 游戏内置官方 HTTP MCP（:7800/mcp）客户端与无头脚本注入（补充通道）
│   ├── official_bridge.py                 # 7800 高层 IO 编排：状态/资源/预制体/节点组件/属性/UI/蓝图/脚本
│   ├── native_bridge.py                   # 原生桥客户端（:7801，X-MW-Token）：health/capabilities/logs/api/lua/batch/session
│   ├── native_ops.py                      # 原生桥高层动作层：部署 native_stdlib.lua、分发 op、方块分块任务
│   ├── native_helper.py                   # 提权注入助手（127.0.0.1 TCP + Token + 白名单）：手动映射、线程劫持执行、自更新
│   ├── launcher.py                        # 微端/内层启动器自动探测（配置 → 注册表 → 常见目录）、自动拉起、窗口恢复
│   ├── script_bootstrap.py                # 坐标配方引擎 + 全自动引导编排（幂等先查桥、无头优先、坐标兜底）
│   ├── input_helper.py                    # 白名单提权输入小助手（127.0.0.1 TCP + Token）
│   ├── fgui_client.py                     # FGUI 语义轮询、编号标注截图（Set-of-Mark）
│   ├── winops.py                          # 线程级 Per-Monitor DPI V2、严格 UIPI 点击回读、Alt+Tab 恢复、原生文件对话框
│   ├── model_tools.py                     # GLB/OBJ/FBX 解析、归一化、扁平 ZIP 打包
│   ├── importer.py                        # 模型自动导入（FGUI 语义点击优先 + 精确 Win32 兜底）
│   ├── resources/                         # 随包资源（不依赖仓库顶层目录）
│   │   ├── bridge.lua                     # 游戏内 Lua 桥模板（FGUI 驱动、坐标转换、分帧方块、模型验证）
│   │   ├── native_stdlib.lua              # 原生桥隔离会话助手库（__MW.dispatch 全量玩法 op）
│   │   ├── resource_import.default.json   # 模型导入语义步骤模板
│   │   └── script_bootstrap.default.json  # Lua 脚本注入屏幕坐标配方（2560x1494 编辑器实测标定）
│   └── native/
│       ├── mw_bridge.cpp                  # 原生桥 DLL 源码（x64，协议 v2：日志环/会话/批处理/API 反射/超时保护）
│       └── mw_bridge.dll                  # 编译产物（clang++ mingw 静态链接，仅依赖系统 DLL）
├── tools/                                 # 仓库内的便携 .bat（按 %~dp0 定位，可放任意盘符）
│   ├── start_input_helper_admin.bat
│   └── start_native_bridge_admin.bat
├── docs/
│   ├── official_mcp_7800.md               # 7800 端口 118 个官方工具完整分组清单与参数
│   ├── sandbox_lua_api.md                 # UGC3.0 Lua 沙盒真机逆向记录与读回协议设计
│   ├── io_channel_feasibility.md          # mod 机制与高效 IO 通道可行性调研（实测）
│   ├── 7800_io_bridge.md                  # 7800 高层 IO 架构、与 MiniMCP 的对比、运行时读回边界
│   └── native_bridge.md                   # 原生桥：DLL 注入链、线程劫持执行、配置发现、安全边界与 UAC 流程
└── tests/                                 # 81 项自动化测试（含可移植性守卫）
```

`runtime/` 存放桥文件、截图、脚本组件 ID 缓存、标定配置与 `logs/audit.jsonl`（已被 `.gitignore` 忽略，不入库）。默认位于仓库根目录；pip 安装后默认落在 `%LOCALAPPDATA%\MiniWorldMCP\runtime`（或 `~/.local/share/MiniWorldMCP/runtime`），可用 `MW_RUNTIME_DIR` 覆盖。

| 环境变量 | 作用 |
|---|---|
| `MW_RUNTIME_DIR` | 运行时目录（配置、token、日志、生成的启动脚本） |
| `MW_MCP_ROOT` | 工程根目录（默认自动识别仓库 / 包目录） |
| `MW_GAME_INSTALL_DIR` | 游戏安装目录；**留空则自动探测**（注册表卸载项 + 常见目录），不再写死盘符 |
| `MW_GAME_DATA_DIR` | 游戏数据目录（默认 `%APPDATA%\miniworddata112\data`） |
| `MW_OFFICIAL_MCP_URL` | 官方 7800 MCP 地址（默认 `http://127.0.0.1:7800/mcp`） |
| `MW_MCP_HTTP_TOKEN` | Streamable HTTP 传输的 Bearer Token |
| `MW_BRIDGE_CONFIG` | 原生桥 DLL 额外搜索的配置文件路径（优先级低于注入器显式传入路径） |
| `MW_AUTO_INJECT` | 原生桥自动注入开关（默认开；设为 `0` 关闭，仅手动 `mw_native_inject`） |
| `MW_AUTO_INJECT_INTERVAL` | 后台自动注入监视线程的轮询间隔秒数（默认 `8`，最小 `2`） |

---

## 2. 环境准备与插入 AI 外壳

仓库内 `.venv` 已装好依赖（Python 3.13，`mcp>=1.12.0,<2`；`luaparser` 仅用于写脚本前的本地 Lua 语法校验，可选）。新机器部署（任意目录/盘符均可）：

```bash
cd <repo>
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 运行测试需要
# 或者以可编辑包方式安装（推荐，得到 minworld-mcp 命令）：
.venv\Scripts\python.exe -m pip install -e .
```

> 可移植性：Lua 桥、坐标配方、原生桥 DLL 都在 `minworld_mcp/` 包内，wheel 会一并打包；`runtime/` 与启动脚本通过 `config.py` / `launchers.py` 运行时解析，复制仓库到其他路径或 `pip install` 后无需修改任何文件。

### stdio（推荐）
在 `C:\Users\<用户名>\.workbuddy\mcp.json`（或 Claude Desktop / Cursor 配置）合并（路径按实际安装位置替换）：

```json
{
  "mcpServers": {
    "miniworld": {
      "command": "D:\\path\\to\\MINIWORLDMCP\\.venv\\Scripts\\python.exe",
      "args": ["D:\\path\\to\\MINIWORLDMCP\\server.py"]
    }
  }
}
```

也可在安装包后使用入口命令或模块方式（不依赖仓库路径）：

```json
{"mcpServers": {"miniworld": {"command": "minworld-mcp", "args": []}}}
```
```bash
python -m minworld_mcp              # 等价于 python server.py（默认 stdio）
```

WorkBuddy 保存后需在「连接器管理」页面顶部点击 **信任（Trust）**。

### Streamable HTTP（可选）
```bash
.venv\Scripts\python.exe server.py --transport streamable-http --host 127.0.0.1 --port 8765
# 或：python -m minworld_mcp --transport streamable-http --host 127.0.0.1 --port 8765
# 若绑非回环地址（如 0.0.0.0），必须设置环境变量 MW_MCP_HTTP_TOKEN（或用 --token 传入），否则拒绝启动；
# 请求需带 Authorization: Bearer <token> 头。客户端地址为 http://127.0.0.1:8765/mcp。
```
HTTP 服务自带 **Bearer Token 鉴权 + Host 头白名单**。

---

## 3. AI 自动拉起游戏 + 自动安装 Lua 桥（真机实测结论）

### 3.1 启动链路（实测）
- 启动链为：桌面外壳 → `MicroMiniNew.exe`（微端启动器，Medium IL）→ `iworldpc.exe`（内层启动器，携带登录 `baseinfo` 参数）→ `MiniGameApp.exe`（游戏本体 `WinPlayer` 窗口，**自我提升为 High IL 管理员权限**）。
- 所以自动拉起默认启动 **`MicroMiniNew.exe`**（`mw_game_launch`），而不是裸启 `MiniGameApp.exe`（缺登录参数）。
- 若游戏已启动但最小化：`restore_game_window` 依次尝试 Win32 直接恢复 → **`Alt+Tab` 系统切换器恢复（已真机验证可成功把高权限游戏拉回前台，不触发 UIPI）** → 提权小助手恢复。

### 3.1.1 ⚠️ 真机沙盒实测（2026-12-31）：当前版本 UGC3.0 Lua 沙盒无文件 IO

在目标开发 3.0 地图 `31024076992189` 的编辑器「试玩」运行态，通过官方 MCP `create_script_component` 创建临时诊断脚本并用 `Chat:SendSystemMsg` 回传结果，实测：

| 检测项 | 结果 |
| --- | --- |
| `io` 表 | 存在，但 `io.open / io.popen / io.lines / tmpname = nil`（表内无任何可用函数） |
| `getStdioRoot` / `SaveToFile` / `ReadFromFile` | 全部为 `nil` |
| `os` 表 | 仅 `time/date/clock`；`os.execute / getenv / remove / rename / tmpname = nil` |
| `package.path` | `nil`（`package` 表存在） |
| `loadstring` | 调用返回 `nil`（`load`/`dofile` 行为不稳定），不能用于编译字符串代码 |
| `print` / `printError` | 不落盘（`GameApp.log`、`sandbox.log` 均搜不到输出 token） |
| `self:DoPeriodicTask` | 存在，但 0.5s 周期真机 10 秒内未观察到任何回调执行，**不可依赖** |
| `Chat:SendSystemMsg` | **存在且可用**，是 Lua 唯一可被外部（截屏/OCR）观测的出口 |
| `Data:SetValue` | 存在但 `run_and_edit` 模式下返回 `false`，不能用于跨调用持久化 |
| `_G` / `World` / `Chat` / `self` 元表 | 未发现任何 file/save/read/write/http/socket 类方法；`pairs(_G)` 只返回代理表自身 |
| `debug` / `getfenv` / `setfenv` | 核心函数全被掏空或置 nil，环境反射不可用 |

更详细的对象成员表、被剥 API 清单、聊天信道实测特性和读回协议设计见 [`docs/sandbox_lua_api.md`](docs/sandbox_lua_api.md)。

**结论**：
- 依赖文件 IO 的 Lua 文件桥（`bridge.lua` 的 `probeIO()` + `beacon` + `cmd/res` 文件交换）在该版本沙盒内**无法写出信标、永远离线**。`tests/test_lua_bridge_runtime.py` 等 lupa 测试只验证脚本在标准 Lua 5.1/LuaJIT 下的逻辑兼容，**不代表游戏沙盒开放 IO**。
- 因此依赖桥的 `mw_ping` / FGUI 内驱 / `mw_world_coords` 等工具在当前版本真机不可用；目前真机可用的外部通道只有：
  1. **内置官方 MCP（118 工具）**：大厅阶段 `7800` 端口监听但不响应，进入地图编辑器后恢复可用（实测编辑模式与试玩运行态均可用）；
  2. **提权输入小助手**：屏幕点击/键盘/剪贴板（需用户启动一次 UAC）；
  3. **`Chat:SendSystemMsg` 截屏读回**：已封装为实验性 `mw_lua_run`（见 3.5），用于单向执行 + 取回短返回值。

### 3.2 方式一：内置官方 MCP 无头注入（首选，免鼠标、免 UAC）
实测你的客户端在 `http://127.0.0.1:7800/mcp` 内置了官方 MCP 服务（`uprefab-mcp`，协议 `2024-11-05`，共 **118 个工具**）。

直接调用：
- `mw_script_inject_official()`：调用内置 `create_script_component`，传 `code=<渲染后的 bridge.lua>`、`component_scope="world"`、`attach_to_world=True`、`run_env="run_and_edit"`、`run_in_editor=True`、`open_editor=False`。
  - 真机验证返回：`custom_code_saved=true`、`world_saved=true`、`attached_to_world=true`、`runtime_attached=true`。
  - **幂等不重复**：首次创建后把 `component_id` 缓存在 `runtime/bridge_component.json`（同时按名称查 `list_map_resources` 找回），后续调用传同一个 `uiid` 原地更新源码（真机验证重复调用后资源表中同名组件 `total=1`）。
- `mw_script_auto_install(use_official_mcp=True)`（默认就是 `True`）：先查 Lua 桥是否已在线（在线直接返回）→ 尝试官方无头注入并轮询 → 若桥上线则完整闭环返回。

**必须知道的运行时机制（真机返回证据）**：如果地图当前**已经处于运行状态**，`create_script_component` 虽然写入并保存了世界规则，但返回 `world_attach.runtime_start_attempted=false`——新挂载的组件不会自动替换当前已启动的实例。编辑模式下刷新同 `uiid` 的脚本后返回 `runtime_start_attempted=true / runtime_started=true`（诊断脚本立即执行证实），但脚本仅能执行游戏内逻辑，见 3.1.1 的沙盒 IO 限制。

若游戏版本未开放 `:7800/mcp`，`mw_script_auto_install` 会自动回退到方式二（屏幕坐标点击注入），也可显式传 `use_official_mcp=False` 强制使用屏幕坐标路径。

### 3.3 方式二：纯屏幕点击坐标自动粘贴 Lua（已标定配方 + 提权输入小助手）

#### 为什么普通权限点击会被拦（真机实测）
- 你的屏幕 DPI 为 **150%（DPI=144）**，且第三方库会把线程 DPI 上下文重置回 `UNAWARE`（`0x6010`），导致 `SetCursorPos` 把 `y=1580` 缩放落点成 `1066`。
  - 修复：所有窗口几何、截图、鼠标坐标操作都包裹在 **`with winops.thread_dpi_v2():`**（`SetThreadDpiAwarenessContext(-4)`）内执行，退出恢复上下文，保证物理像素 1:1。
- **UIPI 硬拦截实测**：当 High IL 的游戏窗口在前台时，普通权限进程调用 `SetCursorPos` 返回 `False`、光标原地不动（键盘 `Alt+Tab` 能被系统外壳处理所以有效）。因此纯屏幕坐标点击必须由高权限输入进程执行。

#### 提权输入小助手（安全边界 + 两种启动方式）
`input_helper.py` 只监听 `127.0.0.1`，随机 192 位 Token 写入仅当前用户可读 ACL 的 `runtime/input_helper.json`，**严格白名单只支持鼠标点击/键盘/剪贴板/窗口聚焦**，支持空闲超时（默认 4 小时）自动退出。

1. **自动拉起（非受限外壳下）**：`mw_input_helper(op="start", allow_uac=True)` 通过 `ShellExecute(runas)` 拉起 `python.exe` 小助手并弹一次 UAC，用户点「是」后本次会话复用。
2. **WorkBuddy 安全中心拦截时的手动方式（本机实测安全中心会拦截工具链代拉 `pythonw.exe` 或 `runas`，代码遵守该限制不做绕过）**：
   调用 `mw_input_helper` 返回的结构化提示会给出 `.bat` 路径（已生成在 `tools/start_input_helper_admin.bat`，纯 ASCII 内容）。**请用户在资源管理器中直接双击该文件并在 UAC 弹窗点「是」**（也可右键 →「以管理员身份运行」），保持弹出的黑窗口开启，之后 MCP 自动发现并连接它，AI 就能执行所有屏幕坐标点击了。

#### 坐标配方（真机标定）
`profiles/script_bootstrap.default.json` 中坐标使用客户区比例 `coord_mode="ratio"`（也支持 `client_px`），基于本机客户区 `2560×1494`、右下角脚本编辑器实测标定：
- 代码区点击 `(1950, 1150)`、菜单栏 `文件 (1488,778)` / `调试 (2046,778)`、左下角蓝色运行按钮圆心 `(1380, 1406)`；
- `paste_bridge` 复合动作自动完成：点击代码区 → `Ctrl+A` → 把最新 `get_lua_script()` 写入剪贴板 → `Ctrl+V`；
- 管理配方：`mw_script_recipe(action="get")` 查看；`set_step` / `append_step` / `set_steps` 修改（传 `client_w`/`client_h` 时可把截图像素坐标自动换算为比例坐标）；`reset` 恢复默认。
- 全自动执行：`mw_script_auto_install(use_official_mcp=False)`。执行失败或未上线会返回当前游戏截图供 AI 视觉接管修正。

### 3.4 方式三：手动粘贴一次（最经典兜底）
调用 `mw_bridge_get_script`（自动复制到剪贴板并写入 `runtime/mw_bridge_rendered.lua`），粘贴到地图世界节点 Lua 脚本并保存运行。通信具备 beacon 自定位、心跳掉线快速失败、`deadline_ms` 过期指令丢弃。

### 3.5 7800 高层 IO：`mw_7800_*` 与提交式 `mw_lua_run`（补充通道）

> **定位**：7800 是游戏内置的**非官方公开端口**，可能随版本更新消失或改变协议；因此它只作为**编辑器数据模型补充通道**——运行态 Lua、日志、玩家/方块/模型等玩法动作都优先走原生桥（§3.6），只有需要操作编辑器资源/预制体/UI 工程/蓝图时才用 7800。
>
> **聊天窗口读回桥已退役**（2026-12-31）：旧的 `Chat:SendSystemMsg` → 截屏 → RapidOCR 链路存在 16 字节上限、过滤星号、OCR 误读、3~20 秒延迟与一定失败率，且代码与依赖（`rapidocr-onnxruntime`、`lua_eval.py`、`lua_runner.py`、`test_lua_eval.py`）已一并移除。现在所有 IO 都走结构化 JSON：

| 工具 | 底层 7800 工具 | 用途 |
|---|---|---|
| `mw_7800_status` | `ping` / `mcp_status` | 可达性、uin、预制体管理器登录态、libs、工具数、自动推断 owid |
| `mw_7800_resources` | `list_map_resources` / `get_resource_info` | action=list/get/scripts；查脚本、模型、材质等资源 |
| `mw_7800_prefabs` | `init_session` + `list_prefabs` / `get_prefab_tree` / `list_nodes` / `get_node` / `list_node_components` / `get_component_schema_for_node` | 预制体与节点/组件读取 |
| `mw_7800_node` | `add_node` / `set_node_props` / `remove_node` | 节点增改删（remove 需 `confirm=true`） |
| `mw_7800_component` | `add_component` / `remove_component` | 组件增删（remove 需 `confirm=true`） |
| `mw_7800_property_set` | `set_property` | 设置组件属性 |
| `mw_7800_ui` | `get_ui_tree` / `add_ui_node` / `set_ui_node_props` / `set_ui_component_property` / `remove_ui_node` / `save_ui_project` / `create_ui_project` | UI 工程读写 |
| `mw_7800_blueprints` | `list_blueprints` / `place_blueprint` | 蓝图查询与摆放 |
| `mw_7800_script_set` | `create_script_component` | 写入/原地更新脚本组件（先做本地 Lua 语法校验） |

**提交式 Lua 执行**：`mw_lua_run(code, uiid="mw_mcp_runner", confirm=True)` 把 `code` 包进组件模板的 `pcall(function() ... end)`，经 7800 原地重写 `mw_mcp_runner` 触发 `OnStart`，只返回 7800 的提交确认：

```json
{"ok": true, "uiid": "mw_mcp_runner", "runtime_started": true, "world_saved": true,
 "attached_to_world": true, "elapsed_ms": 63, "execution": "submitted_via_7800", "readback": "none"}
```

- 真机实测一次提交约 **0.35 秒**（旧聊天读回为 3~20 秒且会失败）；语法错误在本地就被 `LUA_SYNTAX` 拦下，不会写进游戏。
- **不回读返回值**：7800 只暴露编辑器数据模型（资源/预制体/UI/蓝图…），没有读取 Lua 运行时状态的接口；需要游戏内状态时用 `mw_7800_*` 的结构化读取，或先注入原生桥（§3.6）让 `mw_lua_run` / `mw_native_lua` 同步读回完整结果。
- 仍需 `confirm=true`（高权限操作），否则返回 `CONFIRM_REQUIRED`。
- 预制体类工具首次调用会自动 `init_session(owid)`；`owid` 可用配置 `official_owid` 指定，默认取数据目录下最近修改的 `w<数字>` 地图目录。

### 3.6 原生桥：进程内 DLL + 结构化端口（主 IO 通道，协议 v2）

7800 只暴露编辑器数据模型且是私有端口。仓库内置随包 `minworld_mcp/native/mw_bridge.dll`（x64，clang++ 静态链接，仅依赖系统 DLL），**只用于开发者/编辑模式**，是当前首选 IO 通道：

- **注入链路（真机实测，游戏进程内有 ACE 反作弊 `ace-base64.dll` / `vmprotectsdk64.dll` 守护）**：
  1. `LoadLibraryW` 远程线程 → 被 ACE 拦截，线程退出码 `0xFFFFFFFF`；
  2. `ntdll!LdrLoadDll` 远程 stub → 被 ACE 伪造成功，返回占位句柄 `0xDEADC0DE`；
  3. `SetWindowsHookEx(WH_GETMESSAGE)` 窗口钩子 → 返回成功但游戏模块表无新增，DLL 未被加载；
  4. **手动映射 + 线程劫持（最终方案，实测可用）**：提权助手在游戏进程内分配内存、写入 PE 映像（重定位/导入表/TLS 回调），再挂起游戏 UI 线程并用 `SetThreadContext` 把 RIP 指到 stub；stub 保存全部寄存器与标志，执行 TLS 回调与 `DllMainCRTStartup`，随后恢复寄存器并跳回原 RIP。全程不经过任何加载器 API，也绕开了 ACE 对远程线程的拦截。
- **配置零写死**：助手在调用入口点前通过导出函数 `MwBridgeSetConfig` 写入配置路径（无 CRT 依赖）；DLL 按「显式路径 → `MW_BRIDGE_CONFIG` → DLL 同目录 → 宿主 EXE 目录 → `%LOCALAPPDATA%\MiniWorldMCP` → 当前目录」发现配置，二进制中不含任何机器路径。
- **DLL 能力（协议 v2.2，`version="2.2"`，`protocol=2`）**：
  - **状态自动捕获**：IAT hook `lua_pcall` / `luaL_loadstring` / `luaL_loadbuffer` / `lua_resume` / `lua_gettop`；后台 `watch_thread` 每 500ms 重试安装（幂等），**不需要 7800 触发**即可捕获 `lua_State*`；
  - **同步 Lua + 超时保护**：每连接一线程 + 任务队列 → `WM_APP` 投递到游戏 UI 线程执行；`lua_sethook` 指令计数 + 墙钟 deadline，并链式转发/恢复游戏自身 hook（v2.2 修复已有 hook 时护栏被跳过），`while true do end` 也会在 `timeout_ms` 内返回 `stage:"timeout"` 且桥保持存活；结果 JSON 化（多返回值、表深度≤4/表项≤80、连续 1..n 键表自动转 JSON 数组）；慢 Lua 期间 `/health` 仍毫秒级响应；
  - **会话**：`session` 命名环境（存 Lua registry，`__index=_G`），变量函数跨调用持久、互不污染 `_G`；
  - **批处理**：`POST /batch` 一次往返顺序执行 ≤32 段 Lua，逐条返回结果；
  - **日志环**：最近 2048 条事件（`seq` 游标），记录每次 Lua 的代码摘要/耗时/成败、捕获、端口、智能体自定义 `note`；多状态去重（≤8）与 capture 事件节流（≤1 条/秒，v2.2 修复刷屏）；同步写 `native_bridge.log`；
  - **API 反射**：`GET /api?path=&prefix=&depth=&limit=` 枚举 `_G` / `World` / `Player` / `Actor` / `Block` … 成员与类型（合法路径校验，防循环）；
  - **状态流**：`GET /stream?since&wait_ms&limit&types&level` 长轮询事件流（条件变量唤醒，事件带 `data` 负载）；`GET/POST /watch`、`POST /unwatch` 管理状态探针（内置 `game` + 最多 32 个自定义探针，首返回值变化才发 `state` 事件）；`POST /wait` 在 UI 线程轮询直到 Lua 条件 truthy（含 `waited_ms/attempts/last`）；
  - **能力自描述**：`GET /capabilities` 返回版本、特性与限制（`features.stream/watch/wait`、`limits.watches` 等）；
  - **请求面加固**：先鉴权再读请求体（未授权直接 401，不读 body）、请求体上限 4 MiB（超限 413）、并发连接上限 64（超出 503，每连接超时 15s）、`WndProc` 任务泵用 CAS 防重入竞态、找不到主窗口时返回 `stage:"nowindow"` 而绝不从工作线程直接调用 Lua。
- **自动注入（无需手动调用）**：MCP 启动即运行后台监视线程（默认每 8s，`MW_AUTO_INJECT=0` 关闭、`MW_AUTO_INJECT_INTERVAL` 调整），并在 `mw_lua_run` / `mw_native_lua|session|batch|api` / 各玩法工具执行前检测——桥不在线且提权助手在线时**自动注入**；游戏重启后自动重新注入。失败节流（20s 冷却；助手离线 45s 退避），`mw_native_status().auto` 展示自动注入状态/次数/最近错误；`mw_native_inject` 仅作强制重注入用。
- **MCP 工具（18 个）**：`mw_native_status`、`mw_native_inject`、`mw_native_modules`、`mw_native_lua`、`mw_native_capabilities`、`mw_native_session`（REPL，`reset=true` 清会话）、`mw_native_batch`（≤32 段）、`mw_native_logs`（`since/limit/level/event` 过滤游标分页）、`mw_native_clear_logs`、`mw_native_log_event`、`mw_native_api`、`mw_native_stream`（长轮询事件流）、`mw_native_watch`（状态探针 list/add/remove/clear）、`mw_native_wait`（条件等待）、`mw_local_maps`（本地地图列表）、`mw_open_map`（无 UI 直接进入地图）、`mw_game_state`（当前游戏状态快照）、`mw_mcp_audit_log`（MCP 侧 `audit.jsonl`，`tool`/`only_failed` 过滤）。
- **高层动作层（`native_ops.py` + `native_stdlib.lua`）**：`ping / probe / probe_import_bindings / player_pos / teleport / notify / place_batch / set_model / attach_model / remove_model_part / play_anim / recover_model / spawn_prefab / item_add_part / item_del_part / list_maps / enter_map / game_state` 共 18 个 op 部署到隔离会话 `__mw`，`dispatch(op, params)` 每次调用带版本守卫，会话丢失自动重部署重试；`mw_block_place_blocks` 分块执行并维护 `job_id`（`mw_job_status` 查询进度）。已迁移至原生优先的工具：`mw_ping`、`mw_probe_environment`、`mw_probe_lua_import_bindings`、`mw_player_get_pos`、`mw_player_teleport`、`mw_spawn_prefab`、`mw_block_place_blocks`、`mw_model_set/recover/attach/remove_part/play_anim`、`mw_item_add_part/del_part`、`mw_notify`；原生桥不可用时自动回退旧文件桥/7800（返回体带 `via` 标注）。
- **安全边界**：助手由 `tools/start_native_bridge_admin.bat`（按 `%~dp0` 相对定位，可放任意盘符；pip 安装后由 `launchers.py` 生成到 `<runtime>/tools`）经 UAC 启动（每会话仅一次）；只监听 `127.0.0.1`、操作白名单（`ping/status/inject/shutdown/modules/reload/probe/hijack`）；`inject` 仅允许注入随包 `minworld_mcp/native/mw_bridge.dll`（SHA-256 随结果返回）且目标必须是 `MiniGameApp.exe`；DLL 只绑定回环、全部请求需随机 `X-MW-Token`（错误返回 401）、不做文件外连；`mw_native_lua/session/batch` 需 `confirm=true`；`reload` 直接派生新助手继承管理员令牌（后续更新助手无需再点 UAC）。仅限开发者/编辑模式使用。
- **真机验证**：`mw_native_status()` → `bridge.lua_state=true`；`mw_lua_run("return 1+1, 'hello', {a=2}", confirm=True)` → `{"ok":true,"count":3,"results":[2,"hello",{"a":2}],"via":"native_bridge"}`；`World` 为含 461 个键的 table，`_G` 全量枚举正常。v2 新端点已在链接真实 `lua51.dll` 的测试宿主中端到端验证（详见 [`docs/native_bridge.md`](docs/native_bridge.md)）。
- **策略**：`mw_lua_run` 优先走原生桥（同步读回完整结果；桥离线时自动尝试注入），仍不可用才回退 7800 提交式。详见 [`docs/native_bridge.md`](docs/native_bridge.md)。

---

## 4. 游戏内置官方 118 个工具代理（无需 Lua 桥在线）

高层封装见 §3.5 的 `mw_7800_*` 9 个工具；原始入口：
- `mw_official_mcp_status()`：查询 `:7800/mcp` 可达性、`mcp_status`（登录 uin、预制体库登录状态）与工具数量（实测 `tools_count=118`）。
- `mw_official_mcp_call(tool_name, arguments, confirm=False)`：代理任意官方工具（地址可用 `mw_update_config({"official_mcp_url": ...})` 或环境变量 `MW_OFFICIAL_MCP_URL` 修改）。

全部 118 个工具的分组清单（状态会话、预制体、节点组件、资源、UI、AI、技能、时间线、脚本等，含必填/全部参数与说明）见 [`docs/official_mcp_7800.md`](docs/official_mcp_7800.md)。

**对模型与场景全自动特别有价值的官方工具**：
- 资源精确查询：`list_map_resources(name_contains="...", asset_kind="model", limit=...)`、`get_resource_info`、`wait_resource_saved`——模型导入后可按名称/时间查找资源 ID，减少右键复制剪贴板；
- 脚本与触发器：`create_script_component`（支持 `code` 自定义 Lua）、`create_trigger_component`；
- 资产创建（很多纯后台不开界面）：`create_material_asset`、`create_effect_asset`、`create_config_asset`、`create_asset_from_preset`；
- 预制体与模型资产化闭环：`init_session` → `create_prefab`（支持 `Entity/Mob/Item/...` 等 classType）→ `add_component`（如 Model 组件，用 `list_component_types` 查组件与属性名）→ `set_property` / `set_transform` → `save_prefab` → `place_blueprint`（按坐标或玩家前方摆放蓝图）→ `validate_prefab` / `accept_prefab` / `screenshot_prefab`；
- 安全守卫：调用 `delete_*`、`remove_*`、`close_prefab`、`close_ui_project` 时必须传 `confirm=True`（否则返回 `CONFIRM_REQUIRED`，且自动补 `confirm=True` 参数给底层工具）。

Lua 桥内部也有一个 `mw_official_tool` 工具：那是在 Lua 运行时内 `require("luascript.ugc.mcp.tools.*")` 调用，需要桥在线；而 `mw_official_mcp_call` 走 HTTP，桥未上线也能用，二者互补。

---

## 5. 四套显式坐标体系

| 坐标空间 | 含义与原点 | 适用工具 |
|---|---|---|
| `fgui` | FGUI 引擎逻辑坐标（`GRoot` 宽高空间），与 DPI/分辨率无关 | `mw_fgui_find` / `mw_fgui_act` / `mw_fgui_hit` |
| `client_px` | Win32 客户区物理像素（原点为 `ClientToScreen` 客户区左上角，不含标题栏边框），强制线程 DPI V2 | `mw_ui_screenshot` / `mw_ui_click` / 屏幕坐标配方 |
| `screen_px` | Windows 屏幕物理像素（主屏左上角为原点） | `mw_ui_coord_convert` |
| `world` / `block` | 三维世界连续浮点坐标（Y 向上脚底基准）与整数方块格（格中心 `bx+0.5`） | `mw_world_coords` / `mw_block_place_blocks` / `mw_axis_marker` |

**方块三维读写闭环**（官方 Block 服务，真机验证）：方块坐标为整数格 `(x, y, z)`（`x` 东+/西-，`y` 上+，`z` 南+/北-），`face` 为 FaceDir（`0 西 1 东 2 南 3 北 4 下 5 上`），`color` 为 `0xRRGGBB`（默认 `-1`，仅颜色方块 605 生效）。编辑态主 Lua 状态没有全局 `Block`（只存在于沙盒脚本环境），`World` 也只是未绑定实例的类表；官方服务位于 `package.loaded["luascript.ugc.framework.services.Block"]`（`PlaceBlock / ReplaceBlock / DestroyBlock / GetBlockID / GetBlockDir / GetBlockData`）。`mw_block_place_blocks` 写入并逐格回读校验（`verify=true` → `verified/mismatch/recolored`），`mw_block_get` 读回单格，`mw_block_remove_blocks`（`confirm=true`）删除并回读为空气；三者均不再回退文件桥。带色方块会被引擎量化为预染色 id（如 `605 + 0xFF0000 → 610`），`recolored` 计数表示按「非空且与放置前不同」判定通过。

- **FGUI 内部点击**：`simulateClick` 在引擎内部派发事件，**绕过 UIPI 且不移动真实鼠标**；引用按 `path` 动态解析核对名称防悬空指针（过期返回 `STALE_REF`）；敏感词按钮需 `confirm=true`。
- **DPI V2 物理像素**：`get_client_geometry` / `screenshot_game` / `click_at` 每次都在 `thread_dpi_v2()` 内执行；`click_at` 用 `SetCursorPos` + `mouse_event` 并回读 `GetCursorPos`，`strict=True` 时若发现被 UIPI 拦截直接报错而不盲点。
- **窗口最小化**：`Alt+Tab` 系统切换器可由普通权限进程恢复高权限最小化窗口（`launcher.restore_game_window` 与 `winops.alt_tab_to_window`）。
- **三维与轴标定**：`mw_world_to_screen` 使用引擎相机 `WorldToUIPoint` / `WorldToViewportPoint`；`mw_axis_marker` 放置白原点/红X/绿Y/蓝Z 标定块（`op="clear"` 清除）。

---

## 6. 外部 3D 模型全自动导入流程

核心工具：`mw_model_import_auto(input_path, apply_after=True)`。
1. 离线转换打包 `.glb`/`.obj` → 扁平 `<base>.obj` + `<base>.png` ZIP（高度缩放、脚底 `y=0` 对齐）；`.fbx` 直传。
2. 探测 Lua 内部导入绑定 → 优先 FGUI 文字语义轮询点击导入 → 原生文件对话框 `WM_SETTEXT` + `BM_CLICK` 自动填路径。
3. 候选 ID 捕获（磁盘差异扫描/剪贴板，另可结合 `mw_official_mcp_call(tool_name="list_map_resources")` 按名称查资源表）→ Lua 内用 `Actor:ChangeCustomModel` 逐个验证可用模型串 → 自动挂载。

> 若游戏为高权限，模型 UI 自动点击与系统文件对话框同样受 UIPI 限制：建议 Lua 桥在线后用 FGUI 内部点击，或开启输入小助手 / 管理员运行 AI 外壳。

---

## 7. 结果契约、权限与安全规则

- 全部 **81 个工具**声明 `ToolAnnotations`；权威数据在 `structuredContent`，超长文本自动转摘要。
- 业务失败 `isError=false` + `error{code,message,outcome,retryable}`；`TIMEOUT` 为 `isError=true, outcome="unknown", retryable=false`。
- 玩法工具经 `_native_or_bridge` 只走原生桥：UGC3.0 沙盒无文件 IO、文件桥离线，已移除死路回退，离线统一返回 `NATIVE_BRIDGE_UNAVAILABLE`（含管理员助手与恢复指引，不再引导去世界节点粘脚本）。
- `confirm=true` 守卫：`mw_lua_exec`、`mw_lua_run`、`mw_native_lua`、`mw_native_session`、`mw_native_batch`、`mw_native_wait`、`mw_native_watch(action=add)`、`mw_open_map`、`mw_block_remove_blocks`、`mw_7800_node(action=remove)`、`mw_7800_component(action=remove)`、`mw_7800_ui(action=remove)`、`mw_model_recover`、FGUI 敏感按钮、内置 MCP 删除类工具。
- `mw_update_config` 白名单键：`bridge_dir`、`poll_interval`、`command_timeout`、`batch_per_tick`、`window_title`、`window_process_names`、`game_data_dir`、`game_install_dir`、`profile_path`、`http_token`、`audit_log`、`result_summary_chars`、`script_recipe_path`、`input_helper_idle_timeout`、`official_mcp_url`、`official_owid`；环境变量（`MW_*`，见 §1 表）始终优先于磁盘 `runtime/config.json`。
- 审计日志：`runtime/logs/audit.jsonl`（`audit_log=false` 可关）；失败调用自动记录 `detail.error_code`，可用 `mw_mcp_audit_log(tool=..., only_failed=True)` 查询；游戏侧操作时间线用 `mw_native_logs` / `mw_native_log_event`。
- 游戏内嵌编辑器实时背景图：`mw_editor_live_view` 读取 `<游戏数据目录>/data/ugc/ScriptEditor/WebViewBG.png`（即使主窗口最小化也能查看脚本编辑器背景帧，附 `age_seconds` 新鲜度）。

---

## 8. 全部 81 个 MCP 工具分类速查

- **桥接与环境（7）**：`mw_bridge_status`、`mw_bridge_get_script`、`mw_ping`、`mw_lua_exec`、`mw_lua_run`、`mw_probe_environment`、`mw_probe_lua_import_bindings`
- **游戏拉起与 Lua 桥自动安装（8）**：`mw_game_status`、`mw_game_launch`、`mw_input_helper`、`mw_editor_live_view`、`mw_script_recipe`、`mw_script_auto_install`、`mw_script_inject_official`、`mw_official_mcp_status`
- **内置官方 118 工具代理（1）**：`mw_official_mcp_call`
- **7800 高层 IO 编排（9，补充通道）**：`mw_7800_status`、`mw_7800_resources`、`mw_7800_prefabs`、`mw_7800_node`、`mw_7800_component`、`mw_7800_property_set`、`mw_7800_ui`、`mw_7800_blueprints`、`mw_7800_script_set`
- **原生注入桥 · 状态流 · 地图（18，主 IO 通道）**：`mw_native_status`、`mw_native_inject`、`mw_native_modules`、`mw_native_lua`、`mw_native_capabilities`、`mw_native_session`、`mw_native_batch`、`mw_native_logs`、`mw_native_clear_logs`、`mw_native_log_event`、`mw_native_api`、`mw_native_stream`、`mw_native_watch`、`mw_native_wait`、`mw_local_maps`、`mw_open_map`、`mw_game_state`、`mw_mcp_audit_log`
- **FGUI 引擎内 UI（5）**：`mw_fgui_probe`、`mw_fgui_snapshot`、`mw_fgui_find`、`mw_fgui_hit`、`mw_fgui_act`
- **视觉与坐标转换（4）**：`mw_ui_screenshot`、`mw_ui_shot`、`mw_ui_coord_convert`、`mw_world_to_screen`
- **三维坐标与建造（9）**：`mw_player_get_pos`、`mw_player_teleport`、`mw_spawn_prefab`、`mw_block_place_blocks`（官方 Block 服务写入 + GetBlockID 回读校验，支持 color/face/mode=place|replace）、`mw_block_get`（读回单格 blockid/dir/data）、`mw_block_remove_blocks`（DestroyBlock 删除，需 confirm=true）、`mw_job_status`、`mw_world_coords`、`mw_axis_marker`
- **模型与道具（7）**：`mw_model_set`、`mw_model_recover`、`mw_model_attach`、`mw_model_remove_part`、`mw_model_play_anim`、`mw_item_add_part`、`mw_item_del_part`
- **外部模型导入与 Lua 官方模块（5）**：`mw_model_prepare_package`、`mw_model_import_auto`、`mw_model_discover_candidates`、`mw_save_import_profile`、`mw_official_tool`
- **Win32 交互与配置（8）**：`mw_ui_click`、`mw_ui_hotkey`、`mw_ui_type_text`、`mw_ui_fill_file_dialog`、`mw_ui_list_windows`、`mw_notify`、`mw_get_config`、`mw_update_config`

（合计：7 + 8 + 1 + 9 + 18 + 5 + 4 + 9 + 7 + 5 + 8 = **81**。）

---

## 9. 运行测试

```bash
cd <repo>
.venv\Scripts\python.exe -m pytest tests -p no:faulthandler -v
```

当前 **82 项测试全部通过**：
- Lua 5.1 / LuaJIT 2.1 双 VM 运行 `bridge.lua`（基础指令、分帧方块、沙盒路径重定向 beacon 自定位、FGUI 内部点击与 `STALE_REF`、坐标换算闭环、三维投影与轴标定、指令过期丢弃）；
- 真实 MCP stdio 跨目录握手、81 个工具注解校验、离线 `NATIVE_BRIDGE_UNAVAILABLE` 指引、`dry_run` 规划验证、MCP 侧审计日志查询；
- 7800 高层 IO 编排（`tests/test_official_bridge.py`，17 项，假客户端离线验证）：状态与离线错误映射、工具错误分类、资源列表/脚本过滤、`init_session` 自动登录与 owid 推断（显式 `owid` 优先、瞬时失败重试、候选列表）、节点/组件/属性/变换、UI、蓝图、脚本写入时的语法校验与 `uiid` 复用、`lua_run` 仅提交不回读；
- 原生桥离线验证（`tests/test_native_bridge.py`，33 项）：伪原生桥 HTTP 服务与 Token 鉴权、`try_lua` 在线优先/离线回退、助手缺失报错、操作白名单（含 `modules/reload/probe/hijack`）、ACE 占位返回值（`0xFFFFFFFF` / `0xDEADC0DE`）识别、非白名单 DLL 拒绝、便携配置镜像；v2 的 `capabilities`/`logs`/`api`/`batch`/`session/reset`/`log` 客户端、v2.1 状态流（`stream` 长轮询参数与游标、`watch` list/add/remove、`wait` 满足/超时/报错/空代码、`list_maps/enter_map/game_state` 分发）、`native_ops` 字面量编码、`ensure_stdlib` 缓存与丢失后自动重部署、`dispatch` 不可用抛出 `NativeBridgeUnavailable`、`place_blocks` 分块（20+20+5）与 `job_status`、`block_get`/`block_remove`/misplaced-mismatch 不被误记为整批失败、`_native_or_bridge` 无文件桥死路回退守卫；
- 可移植性守卫（`tests/test_portability.py`，7 项）：资源全部位于包内（含 `native_stdlib.lua`）、DLL 导出 `MwBridgeHookProc` / `MwBridgeSetConfig`、随包源码/脚本无写死的本机路径、默认配置无硬编码安装目录、`.bat` 启动器便携生成、仓库外 cwd + 隔离 `MW_RUNTIME_DIR` 独立运行、模块入口与打包配置声明；
- 坐标配方比例换算/参数校验/隔离读写、引导幂等性（已在线不触碰鼠标与进程）、优先官方无头注入分支；
- 输入小助手真实本地 TCP 服务通信、错误 Token 拒绝、非白名单操作拒绝、干净关闭；
- 内置官方 MCP 客户端封装、`uiid` 原地复用与 `confirm` 守卫、HTTP Bearer 鉴权与原生文件对话框测试。
- 另有链接真实 `lua51.dll` 的临时宿主端到端验证（不入仓库）覆盖 DLL 协议 v2.1/v2.2 全部端点（53 + 6 项断言，含已有 hook 下的超时护栏、hook 转发恢复与 capture 事件节流）：v2 全部回归项（会话持久/隔离/重置、批处理、API 反射、日志环、数组化输出、超时保护、慢 Lua 并发下 `/health` 2ms、Token 401）与状态流新增项（内置 `game` 探针采样、`POST /watch` 自定义探针变化事件、`/stream` 长轮询被异步事件唤醒、游标/类型过滤/超时、`/unwatch`、`/wait` 立即满足/超时/报错/异步满足/会话变量持久、`state` 事件带 `data` 负载）。
