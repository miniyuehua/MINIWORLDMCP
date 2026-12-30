# MiniWorld MCP（迷你世界模型与场景自动化 MCP Server）

这是一个**标准的 Model Context Protocol（MCP）服务端**，可以像普通 MCP 插件一样直接插入任何兼容 MCP 的 AI 外壳（WorkBuddy、Claude Desktop、Cursor 等）。

它把**游戏内官方 Lua 脚本（UGC 3.0 组件）作为底层执行核心**，配合本地文件桥、离线 3D 模型转换打包和 Windows UI 自动化，让 AI 通过自然语言完成：

- 游戏内 Lua 官方 API 远程调用、环境探测、玩家传送、聊天通知；
- 真实 3D 模型挂载、候选资源串自动验证、骨骼挂点拼装、动画播放、道具子部件拼装；
- 外部 `.glb` / `.obj` / `.fbx` 模型**全自动转换、打包、导入资源库并解析/验证 `modelStr`**（无需人工点鼠标）；
- 非阻塞分帧批量放置方块（颜色方块堆叠建模）与预制体生成；
- 游戏画面截图回传给多模态 AI（`ImageContent`）、模拟点击/按键/填路径。

> **安全边界**：不注入 DLL、不 Hook 游戏内存、不修改区块二进制存档、不绕过反作弊。Lua 侧只调用官方开放的 UGC 接口，所有外部调用都有 `pcall` 保护。

---

## 1. 目录结构与工程位置

> 本机的 Git 根目录（含 `.git`）是 **`D:\Project\MIINIWORLD\MINIWORLDMCP`**（外层 `D:\Project\MIINIWORLD` 只是父文件夹，不是 git 仓库）。所有 MCP 代码、Lua 脚本和本文档都放在该仓库内。

```text
D:\Project\MIINIWORLD\MINIWORLDMCP\
├── server.py                          # MCP 启动入口（stdio 默认 / streamable-http）
├── lua/
│   └── bridge.lua                     # 游戏内 Lua 桥模板（UGC3.0 Script 组件，OnStart + DoPeriodicTask）
├── minworld_mcp/
│   ├── server.py                      # FastMCP 定义，31 个 MCP 工具
│   ├── bridge.py                      # Python 侧文件桥：beacon 自动发现、原子写入、超时清理
│   ├── config.py                      # 配置、环境变量覆盖、Lua 模板渲染与 token
│   ├── model_tools.py                 # GLB/OBJ/FBX 解析、归一化、OBJ+PNG 扁平 ZIP 打包
│   ├── importer.py                    # 全自动模型导入编排（Lua 探测 + UI 自动导入 + ID 捕获）
│   └── winops.py                      # Win32 窗口/剪贴板/截图/点击/原生文件对话框自动填路径
├── profiles/
│   └── resource_import.default.json   # 资源导入 UI 坐标模板（归一化 0~1 坐标）
├── tests/                             # Lua 5.1 / LuaJIT 真机 VM 测试、MCP stdio 测试、打包与对话框测试
├── requirements.txt                   # 运行依赖（mcp 1.x、Pillow、pywin32）
├── requirements-dev.txt               # 测试依赖（pytest、luaparser、lupa）
└── pyproject.toml
```

运行后生成的临时文件（桥目录、截图、渲染后的 Lua、标定 profile）都放在 `runtime/` 下，已被 `.gitignore` 忽略。

---

## 2. 环境准备

已在仓库内创建 `.venv` 并安装依赖（Python 3.13，MCP SDK `mcp>=1.12.0,<2`，实测 `1.30.0`）。若在新机器部署：

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
# 如需运行测试：
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

---

## 3. 插入 AI 外壳（标准 MCP 接入方式）

### 方式 A：stdio（推荐，AI 外壳自动拉起进程）

`server.py` 会自动把仓库根目录加入 `sys.path`，因此 **AI 外壳的工作目录（cwd）可以是任意位置**。

#### WorkBuddy
编辑 `C:\Users\<你的用户名>\.workbuddy\mcp.json`（注意：**不是** `.mcp.json`），在 `mcpServers` 中合并加入：

```json
{
  "mcpServers": {
    "miniworld": {
      "command": "D:\\Project\\MIINIWORLD\\MINIWORLDMCP\\.venv\\Scripts\\python.exe",
      "args": [
        "D:\\Project\\MIINIWORLD\\MINIWORLDMCP\\server.py"
      ],
      "env": {}
    }
  }
}
```

保存后，打开 WorkBuddy 的「连接器 / 自定义连接器管理」页面，在顶部找到新出现的 `miniworld`，点击 **信任（Trust）** 启用。之后对话中即可直接调用 `mw_*` 工具。

#### Claude Desktop
编辑 `%APPDATA%\Claude\claude_desktop_config.json`，同样把上面 `mcpServers.miniworld` 段落合并进去，重启 Claude Desktop。

#### Cursor
编辑 `C:\Users\<你的用户名>\.cursor\mcp.json`（或项目内 `.cursor/mcp.json`），加入相同的 `mcpServers.miniworld` 配置。

### 方式 B：Streamable HTTP（适合网页端 / 远程 AI 外壳）

先手动启动常驻服务：

```bash
D:\Project\MIINIWORLD\MINIWORLDMCP\.venv\Scripts\python.exe D:\Project\MIINIWORLD\MINIWORLDMCP\server.py --transport streamable-http --host 127.0.0.1 --port 8765
```

在 AI 外壳里添加 URL 类型 MCP 服务器：

```json
{
  "mcpServers": {
    "miniworld-http": {
      "type": "http",
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

---

## 4. 一次性引导：把 Lua 桥放进地图（只需一次）

文件桥协议需要一个在游戏里运行的 Lua 端。通过 MCP 工具 `mw_bridge_get_script` 可自动渲染并复制到剪贴板：

1. 让 AI 调用 `mw_bridge_get_script`（默认 `auto_copy=true`），脚本会进入你的剪贴板，同时写入 `runtime/mw_bridge_rendered.lua`。
2. 在迷你世界中打开一张 **创作工具 3.0（UGC 3.0）** 地图（非旧版工具模式）。
3. 点击右上角 **脚本** 图标，新建/打开 **世界节点脚本**，清空默认模板代码，按 **Ctrl+V** 粘贴。
4. **保存** 并点击 **运行 / 进入游戏（游玩状态）**。
5. 游戏聊天框出现 `[MiniWorld MCP]` 启动提示后，让 AI 调用 `mw_ping` 或 `mw_bridge_status` 验证连通。

之后只要这张地图保持运行，AI 外壳里的所有 MCP 工具都能直接远程执行指令，**不需要再粘贴任何代码**。

### 通信原理（为什么沙盒重定向也能找到）

```text
AI 外壳 (WorkBuddy / Claude / Cursor)
        │  MCP (stdio 或 Streamable HTTP)
        ▼
MiniWorld MCP Server (Python)
        │  写 cmd_<id>.json + 原子更新 cmd_index.json
        │  读 res_<id>.json (done=true)
        ▼
本地文件桥目录（自动发现沙盒实际可写目录）
        ▲  io.open / io_open / SaveToFile 多后端自动回退
        │
游戏内 Lua 桥 (bridge.lua, 世界节点 Script)
   OnStart -> self:DoPeriodicTask(fn, interval, 0)
   每 tick 轮询指令索引 -> pcall 执行官方 API -> 写 JSON 响应
   每 10 tick 写 mw_mcp_beacon.json（含 token 与时间戳）
```

- **Beacon 自定位**：Lua 会在 `BRIDGE_DIR`、`.`、`getStdioRoot()` 及其子目录尝试写 `mw_mcp_beacon.json`。即使沙盒把绝对路径重定向到 `stdio_root`，Python 也能凭 token 和文件修改时间（≤15 秒视为新鲜）找到真实通信目录。
- **不执行过期指令**：Python 每次调用结束（包括超时）都会从 `cmd_index.json` 移除该指令并删除 `cmd_*.json`，避免游戏卡顿恢复后突然执行很久以前的传送或建模指令。

---

## 5. 外部 3D 模型全自动导入流程

核心调用链：**`mw_model_import_auto`**（一个工具串起下面所有环节，AI 也可分步调用）。

### 5.1 离线格式转换与打包（不需要游戏在线）
`mw_model_prepare_package(input_path, target_height=2.0, flip_z=false)`：
- **`.glb`**：纯 Python 解析 GLB v2（节点树、TRS/矩阵变换、accessor byteStride、内嵌贴图或 `baseColorFactor` 纯色贴图），导出 OBJ（UV 做 `1-v` 翻转）+ PNG 贴图；按 `target_height` 自动缩放（角色建议 `2.0`）并把脚底对齐 `y=0`。
- **`.obj`**：归一化缩放/对齐后重新打包。
- **打包规则**：生成扁平（无子文件夹）ZIP，内部 `<base>.obj`、`<base>.png` 与模型内对象名 `o <base>` 三者严格一致（满足官方 OBJ 导入要求）。
- **`.fbx`**：PC UGC 3.0（1.43+）支持直接外部导入 FBX，直接返回原 `.fbx` 路径供导入。

### 5.2 三层自动导入策略（`mw_model_import_auto`）
1. **探测 Lua 内部导入绑定**：在沙盒里搜索 `importResModelZip` 等可能的内部导入函数（若官方开放则优先走纯 Lua 通道）。
2. **Windows UI 自动导入**：
   - 若本机已标定 `profile`（`calibrated=true`），自动按归一化坐标点击「资源库 → 模型 → 新建/导入外部资源」，再通过 `WM_SETTEXT` + `BM_CLICK` 向原生 `#32770` 文件对话框填入资源包路径并点「打开」。
   - **首次未标定时不盲点**：返回 `status="need_ui_steps"` 和游戏当前窗口截图（MCP `Image`），由 AI 外壳视觉定位按钮，自行调用 `mw_ui_click` + `mw_ui_fill_file_dialog` 完成一次导入；或者把点击序列作为 `ui_steps` 参数直接传给 `mw_model_import_auto`。
3. **资源 ID 捕获与 Lua 自动验证**：
   - 扫描导入前后的 `custommodel` / `ugcassets` 目录差异提取资源 ID（自动排除 `blockPhy_` 碰撞文件），并按需执行右键复制 ID 读剪贴板；
   - 生成候选模型串：`UGCObj_<id>`、`UGCOmod_<id>`、`UGCPackage_s_<id>` 等；
   - 通过 Lua 桥在游戏里调用 **`Actor:ChangeCustomModel(objid, modelStr)`**（有明确布尔返回值）逐个试挂载验证，找到真正生效的那个模型串，并可直接挂载到玩家或生物身上（传 `apply_after=true, target="host_player"`）。

之后想把该模型换到别的生物或挂点，只需调用 `mw_model_set(model="...")` 或 `mw_model_attach(...)` 即可，**不再需要重复导入文件**。

### 5.3 首次标定后一键复用
当你通过视觉或手动确定了一组稳定的点击坐标后，调用：

```text
mw_save_import_profile(
  before_file_dialog=[{"name":"打开资源库","x":0.91,"y":0.05}, ...],
  import_wait_sec=5.0
)
```

坐标保存在 `runtime/resource_import.json`（`calibrated=true`）。之后每次 `mw_model_import_auto(input_path="D:/models/sword.glb", apply_after=true)` 即可全程无人值守完成导入+挂载。

---

## 6. Windows 权限（UIPI）注意事项 — 重要

实测本机迷你世界客户端（`WinPlayer` / `迷你世界`）是以**管理员（高完整性级别）**权限运行的，而普通终端启动的 Python 不是管理员。Windows 的 **UIPI（用户界面特权隔离）** 会拦截低权限进程向高权限窗口发送的消息，表现为 `拒绝访问 (错误 5)`。

由此产生的影响是：

| 功能 | 是否受游戏管理员权限影响 |
| --- | --- |
| Lua 文件桥全部功能（Lua 执行、换模型、挂点、动画、方块、传送等） | **完全不受影响**（文件读写不走 UI 消息） |
| 离线模型转换打包 `mw_model_prepare_package` | **完全不受影响** |
| 游戏窗口截图 `mw_ui_screenshot` | 通常可用 |
| 模拟鼠标点击 `mw_ui_click` | 可能被拦截或无效 |
| 向游戏弹出的文件对话框 `SendMessage` 填路径 | **会被拦截**（需同权限级别） |

**解决办法（二选一，仅在使用 UI 自动导入时需要）：**
1. **右键“以管理员身份运行”你的 AI 外壳**（如 WorkBuddy），让它拉起 MCP 子进程，权限即与管理员游戏一致；或
2. 右键游戏启动程序 → 属性 → 兼容性 → **取消勾选“以管理员身份运行此程序”**，让游戏和普通 AI 外壳同为普通权限运行。

不确定当前权限时，调用 `mw_bridge_status`，返回中的 `python_is_admin` 会直接告诉你 MCP 进程当前是否有管理员权限。UIPI 报错时工具也会返回中文处理指引，不会静默失败。

---

## 7. 全部 31 个 MCP 工具一览

### 桥接与环境（6）
| 工具 | 作用 |
| --- | --- |
| `mw_bridge_status` | 检查 Lua 桥是否在线、beacon 新鲜度、当前 MCP 是否管理员权限 |
| `mw_bridge_get_script` | 生成带本机桥目录和 token 的 Lua 桥脚本并复制到剪贴板 |
| `mw_ping` | 测试双向连通性，返回 Lua 读写后端与主机 UIN |
| `mw_lua_exec` | 在游戏 Lua 沙盒执行任意 Lua 代码并返回 `return` 结果（可调用全部官方 API） |
| `mw_probe_environment` | 探测 Lua 全局绑定、可用文件 IO 后端、`getStdioRoot()` 路径 |
| `mw_probe_lua_import_bindings` | 探测客户端是否暴露内部模型导入函数 |

### 玩家、世界、方块、预制体（6）
| 工具 | 作用 |
| --- | --- |
| `mw_player_get_pos` | 获取主机玩家或指定 objid 的坐标 |
| `mw_player_teleport` | 传送玩家/对象到指定坐标 |
| `mw_spawn_prefab` | 生成预制体/生物（支持 `prefab_id` 或 `r2_...` 资源 `asset_id`） |
| `mw_block_place_blocks` | 批量/盒体放置颜色方块，分帧执行不卡主线程，返回 `job_id` |
| `mw_job_status` | 查询批量方块任务进度（`total/done/failed/finished`） |
| `mw_notify` | 在游戏聊天框发送系统消息 |

### 模型挂载、挂点与动画（7）
| 工具 | 作用 |
| --- | --- |
| `mw_model_set` | 给玩家/生物换模型外观，支持多候选串依次用 `ChangeCustomModel` 布尔验证 |
| `mw_model_recover` | 恢复角色初始模型外观 |
| `mw_model_attach` | 按骨骼名 `bone_name` 或挂点编号 `anchor_id` 挂载模型子部件（翅膀/肩甲/武器等） |
| `mw_model_remove_part` | 移除已挂载的子部件 |
| `mw_model_play_anim` | 播放模型动画（`Model:PlayAni` / `Actor:PlayAnim`） |
| `mw_item_add_part` | 给道具实例动态添加模型部件（`Item:AddSubModelPart`） |
| `mw_item_del_part` | 删除道具实例的模型子部件 |

### 外部模型导入（4）
| 工具 | 作用 |
| --- | --- |
| `mw_model_prepare_package` | 离线把 `.glb`/`.obj`/`.fbx` 转成可导入资源包（扁平 OBJ+PNG zip 或直传 FBX） |
| `mw_model_import_auto` | 全自动导入编排：打包 → Lua 探测 → UI 自动导入/填路径 → ID 捕获 → Lua 试挂载验证 |
| `mw_model_discover_candidates` | 扫描磁盘上新出现的自定义模型文件并生成候选 `modelStr` |
| `mw_save_import_profile` | 保存首次标定好的 UI 点击坐标，供后续无人值守导入复用 |

### 视觉与 UI 驱动、配置（8）
| 工具 | 作用 |
| --- | --- |
| `mw_ui_screenshot` | 截取游戏窗口，以 MCP `Image` 格式返回给视觉模型 |
| `mw_ui_click` | 点击窗口坐标（支持 0~1 归一化比例或像素） |
| `mw_ui_hotkey` | 发送组合键（如 `ctrl+v`、`esc`） |
| `mw_ui_type_text` | 向窗口粘贴输入文本（支持中文），可选回车 |
| `mw_ui_fill_file_dialog` | 在系统原生文件对话框中自动填入文件路径并点「打开」 |
| `mw_ui_list_windows` | 列出当前桌面可见窗口（排查窗口句柄） |
| `mw_get_config` | 查看当前配置 |
| `mw_update_config` | 修改持久化配置（`bridge_dir`、`poll_interval`、`command_timeout` 等） |

### 配置优先级与环境变量
优先级：**环境变量 > `runtime/config.json`（由 `mw_update_config` 写入） > 默认值**。

支持环境变量：
- `MW_BRIDGE_DIR`：指定首选桥目录（覆盖 `config.json`）；
- `MW_GAME_DATA_DIR`：游戏数据目录（用于扫描新导入的模型文件）；
- `MW_GAME_INSTALL_DIR`：游戏安装目录。

默认游戏数据目录为 `%APPDATA%\miniworddata112\data`，若你的客户端数据目录不同，可用 `mw_update_config({"game_data_dir": "实际路径"})` 或环境变量修改。

---

## 8. 运行测试

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
.venv\Scripts\python.exe -m pytest tests -p no:faulthandler -v
```

测试覆盖：
- **Lua 5.1 与 LuaJIT 2.1 双运行时真机 VM**（通过 `lupa` 加载真实 `bridge.lua`）：指令往返、Lua 执行、`set_model` 候选回退、骨骼挂载、3×3×3 分帧方块建造；并模拟沙盒禁止写绝对路径、强制重定向到 `getStdioRoot()` 的场景，验证 Python 自动定位重定向目录通信成功。
- **真实 MCP stdio 客户端**：从非仓库工作目录拉起 `server.py` 子进程，完成 MCP 握手、列出 31 个工具、离线 GLB 打包、离线桥状态返回与脚本渲染。
- **真实 Windows `GetOpenFileNameW` 文件对话框**：自动 `WM_SETTEXT` 填路径并点击「打开」，验证文件被正确选中。
- **模型工具单元测试**：合成 GLB 转 OBJ+PNG ZIP（验证对象名、法线/UV 面格式、尺寸与贴图）、FBX 直传、候选模型串生成。
