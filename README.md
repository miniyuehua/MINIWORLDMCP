# MiniWorld MCP（迷你世界模型、脚本与场景全自动 MCP Server）

这是一个**标准 Model Context Protocol（MCP）服务端**，可直接插入 WorkBuddy、Claude Desktop、Cursor 等任意兼容 MCP 的 AI 外壳（支持 `stdio` 与 `streamable-http`）。

本工程以 **Lua 脚本为底层执行核心**，同时打通**游戏客户端内置的官方 HTTP MCP 服务器**（`http://127.0.0.1:7800/mcp`，`uprefab-mcp`），实现：

- **AI 自动拉起游戏与自动安装 Lua 桥（三条路径）**：
  1. **内置官方 MCP 无头注入（首选，免鼠标、免管理员）**：直接调用游戏自带的 `create_script_component`，把渲染后的 `bridge.lua` 源码写入地图资源、挂载世界节点并保存；同一 `uiid` 原地热更新，绝不重复创建组件；
  2. **屏幕坐标点击配方注入**：按真实标定的客户区像素/比例坐标自动点击代码区 → `Ctrl+A` → 粘贴剪贴板中的桥代码 → 保存 → 点运行按钮 → 轮询桥上线，支持坐标配方在线标定；
  3. **剪贴板一键复制人工粘贴**兜底。
- **游戏内置 118 个官方工具代理**：预制体/模型预制体/物品/方块/材质/特效/脚本/UI 工程/AI 行为树/技能时间轴创建、组件与属性修改、资源精确查询、蓝图摆放、验收测试与缩略图截图——纯 HTTP 调用，不依赖 Lua 桥在线，也不需要管理员权限（完整清单见 [`docs/official_mcp_7800.md`](docs/official_mcp_7800.md)）；
- **聊天读回桥（实验性）**：`mw_lua_run` 用官方 MCP 改写固定组件 `mw_mcp_runner` 触发重跑，结果经 `Chat:SendSystemMsg` 扰码分块发出，Python 截屏 OCR 校验解码——在没有文件 IO 的当前沙盒里也能执行一次性 Lua 并取回返回值（上限约 16 个 ASCII 字符，低频、非 100% 成功，详见 [`docs/sandbox_lua_api.md`](docs/sandbox_lua_api.md)）；
- **引擎内 FGUI 界面驱动（Lua 桥在线后）**：按按钮文字语义查找控件、引擎底层 `simulateClick` 内部点击（绕过 Windows UIPI 且不移动鼠标）、输入框写入与事件派发；
- **真实 3D 模型导入与挂载**：外部 `.glb` / `.obj` / `.fbx` 转换打包、导入编排、候选资源 ID 捕获与 `Actor:ChangeCustomModel` 自动验证、骨骼挂点拼装、动画播放、道具子部件；
- **四套显式坐标体系**：`fgui` 引擎逻辑坐标 ↔ `client_px` Win32 客户区物理像素 ↔ `screen_px` 屏幕物理像素 ↔ `world/block` 三维世界与方块格坐标精确互转，三维投影与红绿蓝三色轴标定。

> **安全边界**：不注入 DLL、不 Hook 游戏内存、不修改区块二进制文件。Lua 侧只调用官方脚本接口并 `pcall` 保护；内置 MCP 代理对 `delete_*` / `remove_*` 强制要求 `confirm=true`；提权输入小助手仅监听 `127.0.0.1`、随机 Token 鉴权、只允许鼠标键盘/剪贴板/聚焦窗口白名单操作（绝不执行任意代码或 Shell 命令）。遇到宿主安全中心拦截自动提权时不做绕过，改为提供由用户手动右键运行的 `.bat` 脚本。

---

## 1. 工程位置与目录结构

> 本机 Git 根目录（含 `.git`）是 **`D:\Project\MIINIWORLD\MINIWORLDMCP`**。

```text
D:\Project\MIINIWORLD\MINIWORLDMCP\
├── server.py                              # MCP 启动入口（stdio 默认 / streamable-http）
├── lua/bridge.lua                         # 游戏内 Lua 桥（FGUI 驱动、坐标转换、引擎截图、分帧方块、模型验证）
├── minworld_mcp/
│   ├── server.py                          # FastMCP 定义：52 个工具 + ToolAnnotations + 审计 + HTTP 鉴权
│   ├── bridge.py                          # 文件桥：beacon 自定位、心跳联动、deadline_ms、原子写与重试
│   ├── official_mcp.py                    # 游戏内置官方 HTTP MCP（:7800/mcp）客户端与无头脚本注入
│   ├── lua_eval.py                        # 聊天读回协议：扰码/字母表编码、模板生成、OCR 行解析、校验解码、语法验证
│   ├── lua_runner.py                      # mw_lua_run 高层执行器：改写组件 → 轮询截屏 OCR → 新 run/salt 重试
│   ├── launcher.py                        # 微端/内层启动器查找、进程完整性级别(IL)检查、自动拉起、多策略窗口恢复
│   ├── script_bootstrap.py                # 坐标配方引擎 + 全自动引导编排（幂等先查桥、无头优先、坐标兜底）
│   ├── input_helper.py                    # 白名单提权输入小助手（127.0.0.1 TCP + Token）与手动 .bat 生成器
│   ├── fgui_client.py                     # FGUI 语义轮询、编号标注截图（Set-of-Mark）
│   ├── winops.py                          # 线程级 Per-Monitor DPI V2 上下文保护、严格 UIPI 点击回读、Alt+Tab 恢复、原生文件对话框
│   ├── model_tools.py                     # GLB/OBJ/FBX 解析、归一化、扁平 ZIP 打包
│   ├── importer.py                        # 模型自动导入（FGUI 语义点击优先 + 精确 Win32 兜底）
│   └── config.py                          # 配置（白名单/类型/范围校验，环境变量优先）、token
├── profiles/
│   ├── script_bootstrap.default.json      # Lua 脚本自动注入屏幕坐标配方（基于真机 2560x1494 编辑器实测标定）
│   └── resource_import.default.json       # 模型导入语义步骤模板
├── docs/
│   ├── official_mcp_7800.md               # 7800 端口 118 个官方工具完整分组清单与参数
│   ├── sandbox_lua_api.md                 # UGC3.0 Lua 沙盒真机逆向记录与读回协议设计
│   └── io_channel_feasibility.md          # mod 机制与高效 IO 通道可行性调研（实测）
├── tools/
│   └── start_input_helper_admin.bat       # 供用户【右键以管理员身份运行】的白名单输入小助手启动脚本
└── tests/                                 # 29 项自动化测试
```

`runtime/` 存放桥文件、截图、脚本组件 ID 缓存、标定配置与 `logs/audit.jsonl`（已被 `.gitignore` 忽略，不入库）。

---

## 2. 环境准备与插入 AI 外壳

仓库内 `.venv` 已装好依赖（Python 3.13，`mcp>=1.12.0,<2`，实测 `1.30.0`；`mw_lua_run` 的 OCR 读回依赖 `rapidocr-onnxruntime>=1.2.3`）。新机器部署：

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 运行测试需要
```

### stdio（推荐）
在 `C:\Users\<用户名>\.workbuddy\mcp.json`（或 Claude Desktop / Cursor 配置）合并：

```json
{
  "mcpServers": {
    "miniworld": {
      "command": "D:\\Project\\MIINIWORLD\\MINIWORLDMCP\\.venv\\Scripts\\python.exe",
      "args": ["D:\\Project\\MIINIWORLD\\MINIWORLDMCP\\server.py"]
    }
  }
}
```

WorkBuddy 保存后需在「连接器管理」页面顶部点击 **信任（Trust）**。

### Streamable HTTP（可选）
```bash
# 本机回环：
.venv\Scripts\python.exe server.py --transport streamable-http --host 127.0.0.1 --port 8765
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

### 3.5 方式四（实验性）：`mw_lua_run` 聊天读回桥

在沙盒无文件 IO 的前提下，`mw_lua_run(code, retries=3, timeout=20.0, confirm=True)` 用已打开的 `:7800/mcp` 完成一次「执行 → 取回」：

1. 把 `code` 内联进 `pcall(function() <code> end)` 模板（不能依赖 `loadstring`），用固定 `uiid=mw_mcp_runner` 调 `create_script_component` 原地覆盖并保存，游戏重启该组件即触发 `OnStart`；
2. 结果 `OK\t<文本>` 或 `ERR\t<错误>` 经盐值字节扰码、16 字母无数字字母表编码，每块 4 字节数据 + 1 字节校验 + 1 字节总长度头，最多 5 块，经 `Chat:SendSystemMsg` 发出（每块形如 `Q<run><块字母>:xx yy zz ww vv`）；
3. Python 每 ~0.45s 截屏一次，裁剪聊天列做 RapidOCR，只认本次随机 `run` 字母的块，校验长度与校验字节；缺块/截断/OCR 错字则换新 `run` 与盐值重试。

```python
mw_lua_run("return 6*7", confirm=True)                       # → {"ok": True, "result": "42", ...}
mw_lua_run("return type(Player)", confirm=True)              # → "table"
mw_lua_run("return tostring(World):sub(1,12)", confirm=True) # → "table: 0x032"
mw_lua_run('error("boom")', confirm=True)                    # → ok=False, error="LUA_ERROR", result 含 ":21: boom"
```

已知边界（均为真机实测，详见 `docs/sandbox_lua_api.md`）：
- **返回值上限约 16 个 ASCII 字符**：聊天列只显示 ~6 行，5 块 × 4 字节里还要扣掉盐值、长度头、状态前缀；超长会截断并使本次传输明确失败，不会静默返回空串。
- **消息约 8~10 秒消失**，连续数字/部分字母串会被聊天过滤替换为 `**`，OCR 也会偶发误读，所以成功率并非 100%，单次通常需 1~4 次尝试、3~20 秒。
- 每次提交都会重启 `mw_mcp_runner` 组件；**不适合高频、长时或需要状态保持的 RPC**，定位为低频调试/探测通道。稳定控制面仍是 118 个官方工具 + 输入小助手。
- 执行任意 Lua 属高权限操作，必须显式 `confirm=True`，否则返回 `CONFIRM_REQUIRED`。

---

## 4. 游戏内置官方 118 个工具代理（无需 Lua 桥在线）

工具：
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

- 全部 **52 个工具**声明 `ToolAnnotations`；权威数据在 `structuredContent`，超长文本自动转摘要。
- 业务失败 `isError=false` + `error{code,message,outcome,retryable}`；`TIMEOUT` 为 `isError=true, outcome="unknown", retryable=false`。
- `confirm=true` 守卫：`mw_lua_exec`、`mw_lua_run`、`mw_model_recover`、FGUI 敏感按钮、内置 MCP 删除类工具。
- `mw_update_config` 白名单键新增：`script_recipe_path`、`input_helper_idle_timeout`、`official_mcp_url`（其余原有键不变）；环境变量新增 `MW_OFFICIAL_MCP_URL`。
- 审计日志：`runtime/logs/audit.jsonl`（`audit_log=false` 可关）。
- 游戏内嵌编辑器实时背景图：`mw_editor_live_view` 读取 `<游戏数据目录>/data/ugc/ScriptEditor/WebViewBG.png`（即使主窗口最小化也能查看脚本编辑器背景帧，附 `age_seconds` 新鲜度）。

---

## 8. 全部 52 个 MCP 工具分类速查

- **桥接与环境（7）**：`mw_bridge_status`、`mw_bridge_get_script`、`mw_ping`、`mw_lua_exec`、`mw_lua_run`、`mw_probe_environment`、`mw_probe_lua_import_bindings`
- **游戏拉起与 Lua 桥自动安装（8）**：`mw_game_status`、`mw_game_launch`、`mw_input_helper`、`mw_editor_live_view`、`mw_script_recipe`、`mw_script_auto_install`、`mw_script_inject_official`、`mw_official_mcp_status`
- **内置官方 118 工具代理（1）**：`mw_official_mcp_call`
- **FGUI 引擎内 UI（5）**：`mw_fgui_probe`、`mw_fgui_snapshot`、`mw_fgui_find`、`mw_fgui_hit`、`mw_fgui_act`
- **视觉与坐标转换（4）**：`mw_ui_screenshot`、`mw_ui_shot`、`mw_ui_coord_convert`、`mw_world_to_screen`
- **三维坐标与建造（7）**：`mw_player_get_pos`、`mw_player_teleport`、`mw_spawn_prefab`、`mw_block_place_blocks`、`mw_job_status`、`mw_world_coords`、`mw_axis_marker`
- **模型与道具（7）**：`mw_model_set`、`mw_model_recover`、`mw_model_attach`、`mw_model_remove_part`、`mw_model_play_anim`、`mw_item_add_part`、`mw_item_del_part`
- **外部模型导入与 Lua 官方模块（5）**：`mw_model_prepare_package`、`mw_model_import_auto`、`mw_model_discover_candidates`、`mw_save_import_profile`、`mw_official_tool`
- **Win32 交互与配置（8）**：`mw_ui_click`、`mw_ui_hotkey`、`mw_ui_type_text`、`mw_ui_fill_file_dialog`、`mw_ui_list_windows`、`mw_notify`、`mw_get_config`、`mw_update_config`

（合计：7 + 8 + 1 + 5 + 4 + 7 + 7 + 5 + 8 = **52**。）

---

## 9. 运行测试

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
.venv\Scripts\python.exe -m pytest tests -p no:faulthandler -v
```

当前 **29 项测试全部通过**：
- Lua 5.1 / LuaJIT 2.1 双 VM 运行 `bridge.lua`（基础指令、分帧方块、沙盒路径重定向 beacon 自定位、FGUI 内部点击与 `STALE_REF`、坐标换算闭环、三维投影与轴标定、指令过期丢弃）；
- 真实 MCP stdio 跨目录握手、52 个工具注解校验、`dry_run` 规划验证；
- 聊天读回协议（`tests/test_lua_eval.py`，5 项，用 `lupa.lua51` 实跑模板）：编码/解码闭环、Lua 错误回传、不误读旧消息、中间块缺失检出、超长截断必须判失败、`luaparser` 语法校验；
- 坐标配方比例换算/参数校验/隔离读写、引导幂等性（已在线不触碰鼠标与进程）、优先官方无头注入分支；
- 输入小助手真实本地 TCP 服务通信、错误 Token 拒绝、非白名单操作拒绝、干净关闭；
- 内置官方 MCP 客户端封装、`uiid` 原地复用与 `confirm` 守卫、HTTP Bearer 鉴权与原生文件对话框测试。
