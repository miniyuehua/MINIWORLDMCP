# MiniWorld MCP（迷你世界模型、脚本与场景自动化标准 MCP Server）

这是一个**标准 Model Context Protocol（MCP）服务端**，可直接插入 WorkBuddy、Claude Desktop、Cursor 等任意兼容 MCP 的 AI 外壳（支持 `stdio` 与 `streamable-http`）。

当前版本 **0.8.0** 以进程内原生桥（随包 `minworld_mcp/native/mw_bridge.dll` **v2.6**，`127.0.0.1:7801` + 隔离会话助手库 `native_stdlib.lua` **1.4.1**）为**主通道**，提供同步 Lua、日志环、状态流、无 UI 开图、方块读写闭环、原生 FGUI 驱动与三维/坐标工具；游戏客户端内置官方 HTTP MCP（`http://127.0.0.1:7800/mcp`，`uprefab-mcp`，118 个工具）作为**编辑器数据模型补充通道**。

> **已彻底移除 UGC3.0 下的死路代码**：真机沙盒脚本环境无文件 IO（`io.open`、`loadstring` 等被掏空），旧「文件桥 + 脚本粘贴/配方注入」永远无法上线。本项目已删除 `bridge.py`、`script_bootstrap.py`、`resources/bridge.lua`、`script_bootstrap.default.json` 及 6 个纯文件桥工具（`mw_bridge_status`、`mw_bridge_get_script`、`mw_editor_live_view`、`mw_script_recipe`、`mw_script_auto_install`、`mw_script_inject_official`）。玩法工具**只走原生桥**，离线统一返回结构化 `NATIVE_BRIDGE_UNAVAILABLE`（含提权助手启动指引），绝不引导用户粘贴脚本，也不再回退文件桥。

> **逆向与函数联系维护纪律**：所有反汇编/代理追踪得到的函数调用关系、绑定 RVA、参数签名与文件格式约定，必须登记在 [`docs/function_links_registry.md`](docs/function_links_registry.md)（函数联系总登记表）。任何模块的进一步逆向或 API 封装前，先查该表与 `runtime/lua_bindings.csv`（2007 对自动绑定表），严禁重复反汇编已有成果。

核心能力：

- **原生桥 v2.7.2 + stdlib 1.4.1（不依赖 7800）**：
  - 同步 Lua（`mw_lua_run` / `mw_lua_exec` 同步读回多返回值与结构化 JSON）、命名 REPL（`mw_native_session`）、批处理（`mw_native_batch`）、Lua 表反射（`mw_native_api`）；
  - **端口功能自由控制（v2.4）**：`mw_native_config` 运行时启停端点功能组（`lua/batch/wait/watch/stream/logs/api/modules/session`），禁用端点返回 403 `feature_disabled`，开关持久化到侧车文件跨重启保持（`/health /state /capabilities` 诊断端点常开）；
  - **高信息密度返回（v2.4）**：`mw_lua_run(detail="full")` 额外返回 `timeout_ms`、`hook`（超时护栏状态）、`lua_mem_kb`（执行后 Lua 内存）、`session` 与错误 `error_line`；`/batch` 返回 `ok_count/error_count/elapsed_ms` 汇总；
  - **RTTI 透视层（v2.5）**：`mw_native_rtti` 运行时查询引擎模块的类 → vtable 索引（`vtable[-1]->COL->TypeDescriptor` 反查，与游戏版本无关，旧版 V 类前缀自动剥离匹配），为 L1 vtable 直调与引擎对象类型识别铺路（只读磁盘 memory-mapped 分析，不触碰游戏内存）；
  - **直调基建（v2.7）**：`mw_native_probe` 任意地址只读读（module_rva 回溯离线类身份）；`mw_native_callv_slot` 按类名+槽号直调（运行时虚表解析 + 实例归属护栏，原生调用 0.2~0.5μs）——真机双槽验证 MATCH，L1 直调链路闭环；`mw_native_objects` 堆扫描查找 RTTI 类的候选实例（vtable 指针全内存匹配，ReadProcessMemory 自防护读、纯只读崩溃安全），返回实例地址 + 对象头 hex 预览，把「类索引」升级为「对象发现」，配合反汇编字段偏移可在真实实例上验证语义并铺路 vtable 直调；
  - **状态流**：内置 `game` 探针 + 自定义探针（`mw_native_watch`）、事件长轮询（`mw_native_stream`）、条件等待（`mw_native_wait`）；
  - **无 UI 开图**：`mw_local_maps` 列本地地图、`mw_open_map(worldid, confirm=true)` 调用 `WorldArchiveMgr:requestEnterWorld` 直接进入编辑态；
  - **方块读写闭环**：`mw_block_place_blocks`（`place/replace` + 逐格回读 `verified/mismatch/recolored`）、`mw_block_get`、`mw_block_remove_blocks`（`confirm=true` + 回读为空气）；
  - **原生 FGUI 引擎内驱动**：`mw_fgui_probe / snapshot / find / hit / act` 在主 Lua 状态解析 `GRoot.getInstance(GRoot)`，用 `InputProcessor:simulateClick` 内部点击（**绕过 UIPI、不移动鼠标**，已实测在登录页点击「进入游戏」登录大厅）。
- **官方 7800 MCP 代理与高层 IO**：`mw_7800_*`（9 个）+ `mw_official_mcp_status` / `mw_official_mcp_call`，操作资源、预制体、节点组件、属性、UI 工程与蓝图；`delete_*` / `remove_*` 等强制 `confirm=true`。
- **Lua 模块工具直调**：`mw_official_tool(module="luascript.ugc.mcp.tools.*", tool_name=..., args=...)` 在游戏 Lua 主状态直接调用官方工具模块（支持函数与带 `run` 方法的表，限制模块前缀与返回深度）。
- **外部 3D 模型导入与挂载**：`.glb` / `.obj` / `.fbx` 转换打包（`mw_model_prepare_package`）、导入编排（`mw_model_import_auto`）、`mw_model_*` 挂载与动画、`mw_item_*` 道具部件。
- **智能体急速调用**：`mw_model_quick` 用内容哈希资产登记表（sha256+打包变体→已导入 ID）跳过重复 UI 导入；未命中时用 `ReadDirectoryChangesW` 事件驱动等待替代固定 6.5s 等待与全盘扫描；`mw_scene_commit(confirm=true)` 一次提交批量原生写块 + 模型挂载 + 传送，会话级缓存 World 句柄免重复扫堆；详见 [`docs/native_bridge.md`](docs/native_bridge.md) §3.14。

> **安全边界**：仅用于**开发者/编辑模式**。原生桥助手只监听 `127.0.0.1`、使用随机 192-bit Token 与严格操作白名单；`inject` 仅允许注入随包 `mw_bridge.dll` 且目标进程名必须为 `MiniGameApp.exe`。DLL 只绑回环地址、校验 `X-MW-Token`（先鉴权再读 body），不做反作弊绕过或外连。原生桥只有在用户显式运行提权脚本并同意一次 UAC 后才工作（每会话一次，后续 `reload` 继承管理员令牌免 UAC）。

---

## 1. 工程结构与可移植性

所有只读资源都在 Python 包内，源码与资源中**不含任何写死的本机绝对路径**；既可仓库内直接运行，也可 `pip install` wheel 后从任意工作目录（含中文目录）启动：

```text
<repo>/
├── server.py                              # 兼容入口（等价于 python -m minworld_mcp）
├── pyproject.toml / setup.py              # 打包配置；setup.py 固定 wheel 标签为 py3-none-win_amd64
├── minworld_mcp/
│   ├── __main__.py                        # python -m minworld_mcp 入口
│   ├── server.py                          # FastMCP 定义：76 个工具 + ToolAnnotations + 审计 + HTTP 鉴权
│   ├── config.py                          # 可移植路径解析（MW_RUNTIME_DIR / MW_MCP_ROOT 优先）+ 配置白名单校验
│   ├── launchers.py                       # 生成自提权 .bat 与 <stem>.env.cmd（跨 UAC 保留 MW_RUNTIME_DIR / PYTHONPATH）
│   ├── official_mcp.py                    # 7800 官方 HTTP MCP 客户端与代理 confirm 守卫
│   ├── official_bridge.py                 # 7800 高层 IO 编排（mw_7800_* 底层实现）
│   ├── native_bridge.py                   # 原生桥 HTTP 客户端（:7801）+ 自动注入 / 重注入与镜像配置发现
│   ├── native_ops.py                      # 原生桥动作层：部署 native_stdlib.lua、分发 op、方块分块 job、NativeBridgeAdapter
│   ├── native_helper.py                   # 提权注入助手：多线程 TCP 服务 + op_lock 串行化注入、手动映射 + 线程劫持、免 UAC reload
│   ├── launcher.py                        # 游戏可执行探测（配置 → 注册表 → 常见目录）、自动拉起、窗口恢复
│   ├── input_helper.py                    # 白名单提权输入小助手（鼠标键盘/剪贴板/聚焦，仅 127.0.0.1 + Token）
│   ├── fgui_client.py                     # FGUI 语义轮询与 Set-of-Mark 标注截图（经 NativeBridgeAdapter）
│   ├── winops.py                          # 线程级 Per-Monitor DPI V2、UIPI 点击回读、Alt+Tab 恢复、原生文件对话框
│   ├── model_tools.py / importer.py       # GLB/OBJ/FBX 解析打包与自动导入编排
│   ├── resources/
│   │   ├── native_stdlib.lua              # 隔离会话 __MW 助手库 v1.4.1（主状态服务/方块/FGUI/坐标/轴标定）
│   │   └── resource_import.default.json   # 模型导入语义步骤模板
│   └── native/
│       ├── mw_bridge.cpp                  # 原生桥 DLL 源码 v2.7.2
│       └── mw_bridge.dll                  # 编译产物（x64 静态链接，仅依赖系统 DLL）
├── tools/                                 # 仓库内静态启动脚本（推荐用运行时生成副本以跨 UAC 保留环境）
├── docs/                                  # native_bridge.md（协议）、longevity.md（寿命工程/抗版本更新）、blockop_re.md（BlockOperation 写路径逆向）
└── tests/                                 # 86 项自动化测试（conftest.py 全局隔离真实游戏桥/助手）
```

### 运行时目录与跨 `MW_RUNTIME_DIR` 便携镜像

- 默认 `runtime/`：仓库检出时为 `<repo>/runtime`；pip 安装后位于 `%LOCALAPPDATA%\MiniWorldMCP\runtime`（或 `~/.local/share/MiniWorldMCP/runtime`）。`runtime/` 已被 `.gitignore` 忽略。
- **跨运行目录发现**：当提权助手与 MCP 客户端因启动方式不同拥有不同 `MW_RUNTIME_DIR` 时，助手会把 `native_bridge.json` 与 `native_helper.json` 镜像到每用户共享目录 `%LOCALAPPDATA%\MiniWorldMCP\`（`config.portable_state_dir()`），客户端在默认运行目录不可达时读取镜像，确保找到正在运行的桥与助手。
- **严格隔离守卫**：一旦环境变量 `MW_RUNTIME_DIR` **被显式设置**（如测试、沙盒、隔离外壳），客户端与助手均**只读写该指定运行目录，既不读也不写共享镜像**，绝不会误连本机真实游戏。单元测试另由 `tests/conftest.py` 统一指向不存在路径。

| 环境变量 | 作用 |
|---|---|
| `MW_RUNTIME_DIR` | 运行时目录；**显式设置时同时启用共享镜像隔离** |
| `MW_MCP_ROOT` | 工程根目录（默认自动识别仓库 / 包目录） |
| `MW_GAME_INSTALL_DIR` | 游戏安装目录（留空自动探测注册表卸载项与常见目录） |
| `MW_GAME_DATA_DIR` | 游戏数据目录（默认 `%APPDATA%\miniworddata112\data`） |
| `MW_OFFICIAL_MCP_URL` | 官方 7800 MCP 地址（默认 `http://127.0.0.1:7800/mcp`） |
| `MW_MCP_HTTP_TOKEN` | Streamable HTTP 传输的 Bearer Token（非回环绑定强制要求） |
| `MW_BRIDGE_CONFIG` | 原生桥 DLL 配置发现路径之一（优先级低于 `MwBridgeSetConfig` 显式路径） |
| `MW_AUTO_INJECT` / `MW_AUTO_INJECT_INTERVAL` | 自动注入开关（默认开）与后台轮询间隔秒数（默认 `8`） |

---

## 2. 环境准备与插入 AI 外壳

```bash
cd <repo>
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 运行测试需要（pytest / lupa / luaparser）
# 可编辑安装：
.venv\Scripts\python.exe -m pip install -e .
```

### 打包为 wheel 并跨机器/跨目录安装

```bash
python -m pip wheel --no-deps -w dist .
# 产物文件名形如：minworld_mcp-0.5.0-py3-none-win_amd64.whl
pip install minworld_mcp-0.5.0-py3-none-win_amd64.whl
```

- **wheel 标签说明**：包内含 Windows x64 DLL 与 ctypes Win32 层，不能打 `py3-none-any`（会被误装到 Linux/macOS）；同时 Python 代码本身与 ABI 无关，也不能打锁死单一 Python 版本的 `cp313-cp313-win_amd64`。`setup.py` 自定义 `bdist_wheel.get_tag()` 固定输出 **`py3-none-win_amd64`**，且保持平铺包目录布局（不使用 `.data/purelib` 间接目录），已实测 `pip install --target` 安装后在中文非仓库 cwd 直接导入 DLL 与 `native_stdlib.lua` 并启动 77 个 MCP 工具。

### stdio（推荐）

```json
{
  "mcpServers": {
    "miniworld": {
      "command": "minworld-mcp",
      "args": []
    }
  }
}
```

也可指向仓库解释器与入口脚本（`args: ["D:\\path\\to\\MINIWORLDMCP\\server.py"]`）或 `python -m minworld_mcp`。WorkBuddy 保存配置后需在「连接器管理」页顶部点击 **信任（Trust）**。

### Streamable HTTP（可选）

```bash
python -m minworld_mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

HTTP 服务自带 **Bearer Token 鉴权 + Host 头白名单**；绑定非回环地址（如 `0.0.0.0`）必须提供 `MW_MCP_HTTP_TOKEN`，否则拒绝启动。

---

## 3. 游戏拉起与原生桥上线（主链路）

### 3.1 启动链与 UIPI 边界（实测）

- 启动链：桌面外壳 → `MicroMiniNew.exe`（微端启动器）→ `iworldpc.exe`（携带登录 `baseinfo`）→ `MiniGameApp.exe`（`WinPlayer` 窗口，**自我提升为 High IL 管理员权限**）。
- 自动拉起使用 `mw_game_launch`（默认 `force=False` 时已运行则不重复拉起；内部调用 `MicroMiniNew.exe`，不裸启缺登录参数的 `MiniGameApp.exe`——直启主程序会卡在「更新出错，请重新尝试（1225）」弹窗且 Lua 状态永不建立，2027-01-01 实测复现）。
- **UIPI 硬限制**：普通权限进程对 High IL 游戏窗口的 `SetCursorPos` 会被拦截（`uipi_blocked=true`），但注入式原生桥的 FGUI `simulateClick` **完全在游戏内部派发点击，不受 UIPI 限制**（登录页 `btn_into_login`、大厅/编辑器按钮均已真机验证）。
- 若窗口最小化：`launcher.restore_game_window` 依次尝试 Win32 恢复 → `Alt+Tab` 系统切换器恢复 → 提权小助手。

### 3.1.1 为什么彻底删除文件桥与脚本粘贴注入

真机在目标 UGC3.0 地图沙盒脚本环境（`run_and_edit` 脚本组件）实测：

| 检测项 | 结果 |
|---|---|
| `io.open / io.popen / io.lines / io.tmpname` | 全部为 `nil` |
| `getStdioRoot` / `SaveToFile` / `ReadFromFile` | 全部为 `nil` |
| `os.execute / getenv / remove / rename` | 全部为 `nil` |
| `loadstring` | 调用返回 `nil`，不能编译字符串 |
| `print / printError` | 不落盘（`GameApp.log`、`sandbox.log` 无输出） |
| `Data:SetValue` | `run_and_edit` 下返回 `false` |
| `Chat:SendSystemMsg` | 可用但仅适合文本提示（旧 OCR 读回桥已退役删除） |

而**游戏主 Lua 状态**（经原生桥 `lua_pcall` 直接执行、非沙盒脚本实例）拥有完整的 UGC 服务模块与 `miniui` 对象图。因此：
- 旧的 `bridge.lua` 文件交换桥、beacon、脚本粘贴配方注入与对应 6 个工具、代码已全部删除；
- 所有玩法与 FGUI 动作统一由 `native_stdlib.lua` 在原生桥隔离会话 `__mw` 中执行，离线返回 `NATIVE_BRIDGE_UNAVAILABLE`，`mw_lua_run` 仅在原生桥不可用时回退 7800 提交式（不回读返回值）。

### 3.2 提权原生注入助手（每会话一次 UAC）

`native_helper.py` 以管理员权限运行：
- **多线程与并发安全**：基于 `ThreadingMixIn` TCP 服务，`ping` / `status` 不会被长时间 `inject` 阻塞；`inject` / `hijack` / `reload` 在 `op_lock` 内串行执行，避免两个并发注入同时改写游戏内存。
- **跨权限存活判断**：非提权方对提权进程 `OpenProcess` 失败且 `GetLastError()==ERROR_ACCESS_DENIED (5)` 时判定进程**存活**（修复助手或桥被误判为退出而重复拉起的问题）。
- **跨 UAC 环境保持**：`launchers.resolve_launcher_bat("native_helper")` 总是返回在 `<runtime>/tools/` 下生成的启动脚本，并在同目录生成 `start_native_bridge.env.cmd`（写入 `MW_RUNTIME_DIR`、`PYTHONPATH`、`MW_GAME_INSTALL_DIR`）。`.bat` 在 UAC 自提权前后各 `call` 一次该 env 文件，确保提权后的助手与 MCP 进程共享同一个运行目录与同一份包源码。
- **免 UAC 自更新**：`reload` 由已提权的助手派生子进程（继承管理员令牌），子进程环境补全包父目录 `PYTHONPATH`；父进程精确等待 `HELPER_INFO_PATH` 中 **pid 等于新子进程 pid** 的信息写入后才报告新 pid，绝不误读旧的便携镜像信息。

启动方式（双击后同意一次 UAC）：MCP 返回的 `launcher_hint()` 路径（`<runtime>/tools/start_native_bridge_admin.bat`）。仓库内 `tools/start_native_bridge_admin.bat` 同样支持 `%~1` 传入 `MW_RUNTIME_DIR` 并在 UAC 时透传。

### 3.3 提权输入小助手（仅用于 Win32 文件对话框等场景）

`input_helper.py` 只监听 `127.0.0.1`，随机 Token 鉴权、严格鼠标键盘/剪贴板/聚焦白名单。游戏内按钮与 UI 优先用 `mw_fgui_*`（不受 UIPI 限制）；仅在模型导入原生文件对话框等 FGUI 不覆盖的环节使用 Win32 输入。`mw_input_helper` 返回的启动器同样由 `launchers.resolve_launcher_bat("input_helper")` 生成并跨 UAC 保留环境。跨权限 `_pid_alive` 对 `winerror==5` 同样按存活处理。

### 3.4 7800 高层 IO 与提交式 `mw_lua_run`（补充通道）

7800 是游戏内置的非公开编辑器数据模型端口（大厅可能不响应，进入编辑器后可用），只用于资源/预制体/UI 工程/蓝图等数据模型操作：

| 工具 | 用途 |
|---|---|
| `mw_7800_status` | 可达性、uin、预制体库登录态、工具数、自动推断 owid |
| `mw_7800_resources` | 资源列表/详情/脚本过滤 |
| `mw_7800_prefabs` | 自动 `init_session` 后读预制体/节点/组件树与 schema |
| `mw_7800_node` / `mw_7800_component` | 节点与组件增改删（remove 需 `confirm=true`） |
| `mw_7800_property_set` | 设置组件属性 |
| `mw_7800_ui` | UI 工程树/节点/属性/保存 |
| `mw_7800_blueprints` | 蓝图查询与摆放 |
| `mw_7800_script_set` | 脚本组件写入/原地更新（本地先做 Lua 语法校验） |

当原生桥离线时，`mw_lua_run(code, confirm=true, timeout_ms=...)` 回退 7800 `create_script_component` 原地重写 `mw_mcp_runner` 触发 `OnStart`：只返回 `submitted_via_7800` 提交确认，**不回读返回值**。7801 是主通道；设置环境变量 `MW_7800_FALLBACK=0` 可彻底禁用 7800 回退（单通道部署，离线时直接返回结构化 `NATIVE_BRIDGE_UNAVAILABLE`）。

### 3.5 原生桥 v2.5 与 stdlib 1.4.1（主通道）

- **注入链**：`LoadLibraryW`（ACE 拦截 `0xFFFFFFFF`）→ `LdrLoadDll`（伪造占位 `0xDEADC0DE`）→ `SetWindowsHookEx`（未真正加载）→ **手动映射 + 线程劫持（可用）**。入口前通过导出 `MwBridgeSetConfig` 传入 `native_bridge.json` 路径。
- **v2.2 → v2.3 加固与修复**：
  - 超时护栏链式 hook：保存游戏已有 hook，合并 `prev_mask | LUA_MASKCOUNT` 并转发事件，结束恢复原 hook/mask/count；`while true do end` 与协程内死循环均受 `timeout_ms` 墙钟约束，游戏自身 hook 不被吞掉（协程 wrap 死循环宿主实测约 0.35s 超时返回 `stage:"timeout"`）。
  - **非法 JSON 修复**：`math.huge` / `-math.huge` / `NaN` 在 JSON 序列化中原先输出非法 `inf`/`-inf`/`nan` 且强转 `long long` 触发未定义行为；v2.3 用 `std::isfinite` 分别输出字符串 `"inf"` / `"-inf"` 与 `null`。
  - **配置与日志路径转义/CJK 修复**：DLL 的 JSON 字符串字段解析现在正确还原 `\\`、`\"`、`\n` 等转义（原先把 `\\` 当普通字符导致路径双反斜杠打不开）；文件打开使用 `_wfopen`（先 UTF-8 `MultiByteToWideChar` 再 CP_ACP），支持中文路径与中文日志文件名，日志句柄按路径缓存并保持每行 `fflush`。
  - capture 日志去重（≤8 状态指针）与 ≤1 条/秒节流保持有效。
- **v2.3 → v2.4：运行时功能开关与高信息密度返回**：
  - **功能开关**：`GET/POST /config` 读写端点功能组开关表（`lua/batch/wait/watch/stream/logs/api/modules/session/config`）；被禁用的端点返回 HTTP 403 `{"ok":false,"error":"feature_disabled","feature":"...","hint":...}`；`/health /state /capabilities` 诊断端点永远可用。开关通过 POST（`persist=true` 默认）写入主配置同目录的侧车文件 `native_bridge_features.json`，DLL 重载/游戏重启后自动恢复；侧车路径按 UTF-8→宽字符规则打开（支持中文目录）。
  - **高信息密度**：`/lua` 响应统一追加 `elapsed_ms`；`detail:"full"` 追加 `timeout_ms`、`hook`（超时护栏是否武装）、`lua_mem_kb`（执行后 `collectgarbage("count")`）、`session` 与运行/加载错误的 `error_line`（从 `[string "=mw_bridge"]:N:` / LuaJIT 短格式 `mw_bridge:N:` 解析）；`/batch` 追加 `ok_count`、`error_count` 与整批 `elapsed_ms`。MCP 层 `mw_lua_run(detail="full")` 透传。
  - **7800 回退开关**：`MW_7800_FALLBACK=0` 禁用 `mw_lua_run` 的 7800 提交式回退，强化 7801 单通道部署。
  - **独立宿主验证**：链接真实 `lua51.dll` 的宿主进程注入 v2.4 共 21 项断言全部 PASS（默认开关表、中文目录侧车持久化与跨重启恢复、403 守卫与重新启用、detail=full 元信息与 `lua_mem_kb`、`error_line=2` 解析、`/batch` 汇总、capabilities 运行时开关与 `/config` 端点声明）。
- **主 Lua 状态真实绑定（stdlib 1.4.1 的关键事实）**：
  - `_G` 中 `Block / Player / Actor / Chat / Item / Mod / GameObject` 均为 `nil`；官方服务必须从 `package.loaded["luascript.ugc.framework.services.<Name>"]` 获取并**冒号调用**（`fn(self, ...)`）。`stdlib` 的 `ugc_service()` 统一处理。
  - `Player` 服务有 `GetHostUin()`（返回宿主 UIN），**没有** `GetPosition`；位置由 `Actor` 服务 `GetPosition(uin)` 读取，其返回值是**多返回值数字 `(x, y, z)`** 而非 table（`pos_xyz` 兼容两种形式）。
  - FGUI 根 `_G.GRoot` 是 table：需 `GRoot.getInstance(GRoot)` 拿到 `miniui.GComponent` userdata；`numChildren` 是**方法**而非数值字段，`getChildAt(i)` 为 **0 基索引**，`localToGlobal({x=0,y=0})` 传单个 table；`ui_act` 通过 `getInputProcessor():simulateClick(node)` 点击。`ui_find` 的 `cls` 支持按方法签名识别的 `miniui.GButton` / `miniui.GTextInput` / `miniui.GComponent` / `miniui.GText`（真实 miniui userdata 的 `tostring` 均为 `userdata: 0x...`，元表隐藏了类名，因此按方法签名归类）。
- **stdlib 1.4.1 ops**：`ping / probe / probe_import_bindings / player_pos / teleport / notify / block_get / place_batch / block_remove / set_model / attach_model / remove_model_part / play_anim / recover_model / spawn_prefab / item_add_part / item_del_part / list_maps / enter_map / game_state / ui_probe / ui_snapshot / ui_find / ui_hit / ui_act / ui_coord_convert / world_coords / axis_marker / official_tool / world_to_screen`。部署在隔离会话 `session="__mw"`，`native_ops.dispatch` 每次校验 `__MW.version` 与包内 stdlib 版本一致，不一致自动重部署并透明重试（不污染 `_G`）。
- **客户端多配置回退**：`native_bridge._http` 在默认配置不可达（`BRIDGE_UNREACHABLE`）或鉴权失败（`HTTP 401/403`，例如助手重启后旧 token 过期）时自动尝试其他候选配置（默认配置 + 便携镜像配置），成功后缓存可用 `(port, token)` 优先使用；显式 `MW_RUNTIME_DIR` 时只尝试该目录配置。
- **原生桥不可用时**：所有纯原生玩法/FGUI 工具统一走 `_native_op` 返回 `ok=false, offline=true, error.code=NATIVE_BRIDGE_UNAVAILABLE`，附当前生成的管理员启动器路径与恢复建议，不触碰文件桥。

---

## 4. 游戏内置官方 118 个工具代理

- `mw_official_mcp_status()`：查询 `:7800/mcp` 可达性、`mcp_status` 与工具数量（实测 `118`）。
- `mw_official_mcp_call(tool_name, arguments, confirm=False)`：代理任意官方工具；`delete_*` / `remove_*` / `close_prefab` / `close_ui_project` 必须 `confirm=true`。

完整清单见 [`docs/official_mcp_7800.md`](docs/official_mcp_7800.md)。`mw_official_tool` 与 `mw_official_mcp_call` 互补：前者在 Lua 主状态内直接 `require` 模块执行（限 `luascript.*` 前缀，支持 `.run` 表对象），后者走 7800 HTTP。

---

## 5. 显式坐标体系

| 坐标空间 | 含义与原点 | 适用工具 |
|---|---|---|
| `fgui` | FGUI 根逻辑坐标（根宽高由 `GRoot:getWidth/getHeight` 读得，如 1305×720，与物理像素不一定 1:1） | `mw_fgui_*` / `mw_ui_coord_convert` |
| `client_px` | Win32 客户区物理像素（不含标题栏，强制线程 DPI V2） | `mw_ui_screenshot` / `mw_ui_click` |
| `screen_px` | Windows 屏幕物理像素 | `mw_ui_coord_convert` |
| `world` / `block` | 三维连续世界坐标（Y 向上）与整数方块格（格中心 `bx+0.5`） | `mw_world_coords` / `mw_block_*` / `mw_axis_marker` |

- **坐标换算闭环**：`ui_coord_convert` 在 `fgui / client_px / screen_px` 间双向换算（已修复非 1:1 尺寸下高度字段 `gh` 因 `and/or` 丢失导致纵向不缩放的问题）。`mw_ui_coord_convert` 同时附带当前窗口几何 `window_geometry`。
- **方块坐标约定**：整数格 `(x, y, z)`（`x` 东+/西-，`y` 上+，`z` 南+/北-），`face` 为 `0 西 1 东 2 南 3 北 4 下 5 上`。带色 605 会被引擎量化为预染色 id（`0xFF0000 → 610`），带色校验按「非空且与写入前不同」计入 `recolored`。方块 API 对边界哨兵格（如 `blockid=4095`）可能返回 `true` 但不改变方块，`verify` 的 `GetBlockID` 回读会如实暴露 `mismatch`。
- **三维相对定位**：`world_coords(op="relative")` 用 `read_pos` + `Actor:GetFaceDirection` 的 `atan2(dx, dz)` 计算 yaw（约定 `yaw=0` 朝 `+Z`，`fx=sin(yaw), fz=cos(yaw)`），输出前向/右向/向上偏移后的世界与方块格坐标；也可显式传 `yaw_deg`。
- **轴标定**：`mw_axis_marker` 放置白原点、红 `+X`、绿 `+Y`、蓝 `+Z` 标定块（`length` 限 1..32），记录 group 于会话内，`op="clear"` 逐格 `DestroyBlock` 并回读 `GetBlockID==0` 计 `verified`。
- **相机投影**：`mw_world_to_screen` 查找 `Camera` / `CameraManager` 并尝试 `WorldToUIPoint / WorldToViewportPoint / WorldToScreenPoint`；主状态无相机投影绑定时返回明确 `success=false`，不伪造坐标。
- **FGUI 安全引用**：`ui_act` 按 `path`（或 `ref` 映射的 `path`）解析并核对节点名称，路径越界或名称变化返回 `STALE_REF`（已修复 `fguiRoots("groot")` 未映射到 `GRoot` 导致所有路径引用误报 STALE_REF 的 bug）；按钮文字含购买/删除/退出等敏感词或方法名含 delete/remove 等时必须 `confirm=true`。

---

## 6. 外部 3D 模型导入流程

核心入口：`mw_model_import_auto(input_path, apply_after=True)`。
1. 离线转换 `.glb`/`.obj` → 扁平 `<base>.obj` + `<base>.png` ZIP（高度归一、脚底 `y=0`）；`.fbx` 直传。
2. 通过 `NativeBridgeAdapter` 探测内部导入绑定并优先使用 FGUI 语义点击（`fgui_client` / `importer` 已与文件桥解耦，仅依赖 `bridge.call/action/status` 形态的适配器接口），文件对话框使用 Win32 `WM_SETTEXT` + `BM_CLICK`（受 UIPI 约束时可用提权输入小助手）。
3. 候选模型串用 `Actor` 服务 `ChangeCustomModel` 或 `GameObjectService:FindObject` → `Model` 组件逐个验证并挂载。

---

## 7. 结果契约、权限与配置白名单

- 全部 **76 个工具**声明 `ToolAnnotations`；权威数据在 `structuredContent`。
- 业务失败 `isError=false` + `error{code,message,outcome,retryable}`；`TIMEOUT` 为 `isError=true, outcome="unknown", retryable=false`。
- 纯原生玩法/FGUI 工具只走 `_native_op`（原生桥），离线返回 `NATIVE_BRIDGE_UNAVAILABLE`，无文件桥回退。`mw_lua_run` 是唯一保留 7800 提交式回退的执行工具（返回体明确标注 `execution="submitted_via_7800"`）。
- `confirm=true` 守卫：`mw_lua_exec`、`mw_lua_run`、`mw_native_lua`、`mw_native_session`、`mw_native_batch`、`mw_native_wait`、`mw_native_watch(action=add)`、`mw_open_map`、`mw_block_remove_blocks`、`mw_7800_*` 删除类、`mw_model_recover`、FGUI 敏感操作与 `mw_official_mcp_call` 删除类。
- `mw_update_config` 白名单键：`poll_interval`、`batch_per_tick`、`window_title`、`window_process_names`、`game_data_dir`、`game_install_dir`、`profile_path`、`http_token`、`audit_log`、`result_summary_chars`、`input_helper_idle_timeout`、`official_mcp_url`、`official_owid`（已移除 `bridge_dir`、`command_timeout`、`script_recipe_path` 等文件桥遗留键）。
- 审计日志：`runtime/logs/audit.jsonl`（`mw_mcp_audit_log` 查询，`only_failed=true` 过滤失败）；游戏侧日志用 `mw_native_logs` / `mw_native_stream`。

---

## 8. 全部 81 个 MCP 工具分类速查

- **桥接与 Lua 环境（5）**：`mw_ping`、`mw_lua_exec`、`mw_lua_run`、`mw_probe_environment`、`mw_probe_lua_import_bindings`
- **游戏拉起与输入小助手（3）**：`mw_game_status`、`mw_game_launch`、`mw_input_helper`
- **官方 7800 代理与高层 IO（11）**：`mw_official_mcp_status`、`mw_official_mcp_call`、`mw_7800_status`、`mw_7800_resources`、`mw_7800_prefabs`、`mw_7800_node`、`mw_7800_component`、`mw_7800_property_set`、`mw_7800_ui`、`mw_7800_blueprints`、`mw_7800_script_set`
- **原生注入桥 · 状态流 · 功能开关 · RTTI/对象层 · 地图（21）**：`mw_native_status`、`mw_native_inject`、`mw_native_modules`、`mw_native_rtti`、`mw_native_objects`、`mw_native_probe`、`mw_native_callv_slot`、`mw_native_callv`、`mw_native_lua`、`mw_native_capabilities`、`mw_native_config`、`mw_native_session`、`mw_native_batch`、`mw_native_logs`、`mw_native_clear_logs`、`mw_native_log_event`、`mw_native_api`、`mw_native_stream`、`mw_native_watch`、`mw_native_wait`、`mw_local_maps`、`mw_open_map`、`mw_game_state`、`mw_mcp_audit_log`
- **FGUI 引擎内 UI（5）**：`mw_fgui_probe`、`mw_fgui_snapshot`、`mw_fgui_find`、`mw_fgui_hit`、`mw_fgui_act`
- **视觉与坐标转换（4）**：`mw_ui_screenshot`、`mw_ui_shot`、`mw_ui_coord_convert`、`mw_world_to_screen`
- **三维、方块与建造（10）**：`mw_player_get_pos`、`mw_player_teleport`、`mw_spawn_prefab`、`mw_block_place_blocks`、`mw_block_get`、`mw_block_remove_blocks`、`mw_job_status`、`mw_world_coords`、`mw_axis_marker`、`mw_notify`
- **模型与道具（7）**：`mw_model_set`、`mw_model_recover`、`mw_model_attach`、`mw_model_remove_part`、`mw_model_play_anim`、`mw_item_add_part`、`mw_item_del_part`
- **外部模型导入与 Lua 官方模块（5）**：`mw_model_prepare_package`、`mw_model_import_auto`、`mw_model_discover_candidates`、`mw_save_import_profile`、`mw_official_tool`
- **Win32 交互与配置（7）**：`mw_ui_click`、`mw_ui_hotkey`、`mw_ui_type_text`、`mw_ui_fill_file_dialog`、`mw_ui_list_windows`、`mw_get_config`、`mw_update_config`

（合计：5 + 3 + 11 + 24 + 5 + 4 + 10 + 7 + 5 + 7 = **81**。）

---

## 9. 运行测试

```bash
cd <repo>
.venv\Scripts\python.exe -m pytest -q
```

当前 **86 项测试全部通过**（`pyproject.toml` 已限定 `testpaths = ["tests"]`，不会误收集 `runtime/` 下的临时真机脚本）：
- `tests/conftest.py` 全局自动隔离：为每个测试显式设置 `MW_RUNTIME_DIR` 并把桥/助手配置指向不存在的临时路径，确保单测永远不会误连本机真实游戏或提权助手。
- **stdlib 1.4.1 双 VM 测试**（`test_coordinates_fgui.py`）：在 lupa `lua51` 与 `luajit21` 中按主 Lua 状态真实形态 mock（全局 `Block/Player/Actor=nil`、`package.loaded` 服务模块冒号调用、`Actor:GetPosition` 多返回数字、`GRoot` table 的 `getInstance`、方法型 `numChildren`、0 基 `getChildAt`、单 table 参数 `localToGlobal`），覆盖 FGUI 探测/查找/hit/simulateClick/敏感词守卫/`STALE_REF`、非 1:1 尺寸坐标往返、`player_pos`、方块带色量化读写删、相对朝向换算、轴标定放置清除与 `official_tool` 白名单。
- **MCP stdio 端到端**（`test_mcp_stdio.py`）：非仓库 cwd 拉起真实子进程完成握手，精确断言 81 个工具全集（且 6 个已删文件桥工具不在其中）及全部 `ToolAnnotations`；离线 `mw_ping` 返回 `NATIVE_BRIDGE_UNAVAILABLE` 且不引导粘脚本、confirm 守卫、离线 FGUI 探测、模型打包与审计日志。
- **原生桥与隔离单元测试**（`test_native_bridge.py`）：伪 HTTP 桥鉴权、状态流/探针/等待、stdlib 自动重部署、方块分块与 `requested_total/truncated` 截断标志、`_native_op` 无文件桥回退、`mw_ping` 与 `mw_lua_run` 的 `timeout_ms` 参数透传、`MW_RUNTIME_DIR` 镜像隔离、`OpenProcess` error 5 存活判定；v2.4 新增 `mw_native_config` 功能开关 get/set/403 守卫、未知功能名客户端拒绝、`detail="full"` 透传与 `MW_7800_FALLBACK=0` 回退禁用、`mw_native_config` 离线结构化返回。
- 另有链接真实 `lua51.dll` 的独立测试宿主验证 v2.4 的 21 项断言（功能开关表、中文目录侧车持久化与跨重启恢复、403 守卫、`detail="full"` 高密度元信息、`error_line` 解析、`/batch` 汇总、capabilities 声明）；此前 v2.3 的 12 项断言（链式超时、协程死循环、`inf/-inf/NaN` JSON、CJK 路径）与真机 PID 2912 回归（FGUI 登录点击、`mw_open_map`、方块读写删闭环、轴标定）已全部通过。
- **可移植性与打包验证**（`test_portability.py`）：死文件已删除断言、源码无机器路径扫描（含本机用户目录）、启动器 `env.cmd` 跨 UAC 双次 `call`、从干净副本构建 `py3-none-win_amd64` wheel 并校验 zip 内容与平铺布局、`pip install --target` 后在中文非仓库 cwd 导入随包 DLL/stdlib 并加载 81 工具。
