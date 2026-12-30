# MiniWorld MCP（迷你世界模型与场景自动化 MCP Server）

这是一个**标准的 Model Context Protocol（MCP）服务端**，可以直接作为插件插入任何兼容 MCP 的 AI 外壳（WorkBuddy、Claude Desktop、Cursor 等）。

它以**游戏内官方 Lua 脚本（UGC 3.0 组件）作为底层执行核心**，具备三套深度打通的坐标体系（FGUI 引擎逻辑坐标 ↔ Win32 客户区物理像素 ↔ 游戏三维世界/方块格坐标），让 AI 通过自然语言完成：

- **引擎内 FGUI 界面驱动**：按按钮文字语义查找控件、调用引擎底层 `simulateClick` 内部点击、输入框文本写入与事件派发——**不移动鼠标、不怕 DPI/分辨率变化、不受 Windows UIPI 管理员权限拦截**；
- **真实 3D 模型导入与挂载**：外部 `.glb` / `.obj` / `.fbx` 自动转换、打包、导入、资源 ID 捕获与候选模型串自动验证；挂点拼装、动画播放、道具子部件拼装；
- **三维坐标精确控制**：世界浮点坐标与方块格坐标互转、相对玩家朝向的前/右/上偏移计算、相机 `WorldToUIPoint` 投影、三色坐标轴标定块放置与清除、非阻塞分帧批量建造方块；
- **视觉闭环**：引擎内截图（回退 DPI 感知客户区截图）+ 图上编号框标注（Set-of-Mark）回传给多模态 AI。

> **安全边界**：不注入 DLL、不 Hook 游戏内存、不修改区块二进制存档。Lua 侧只调用官方脚本接口并全部 `pcall` 保护。

---

## 1. 工程位置与目录结构

> 本机 Git 根目录（含 `.git`）是 **`D:\Project\MIINIWORLD\MINIWORLDMCP`**（外层 `D:\Project\MIINIWORLD` 不是 git 仓库）。

```text
D:\Project\MIINIWORLD\MINIWORLDMCP\
├── server.py                          # MCP 启动入口（stdio 默认 / streamable-http）
├── lua/
│   └── bridge.lua                     # 游戏内 Lua 桥（含 FGUI 驱动、坐标转换、引擎截图、三维标定）
├── minworld_mcp/
│   ├── server.py                      # FastMCP 定义，42 个工具 + HTTP Bearer 鉴权中间件
│   ├── bridge.py                      # 文件桥：beacon 发现、心跳存活联动、deadline_ms、原子写
│   ├── fgui_client.py                 # FGUI 语义轮询编排、Set-of-Mark 图上编号标注
│   ├── winops.py                      # Per-Monitor DPI V2 客户区几何、SendInput 注入、原生文件对话框
│   ├── model_tools.py                 # GLB/OBJ/FBX 解析、归一化、OBJ+PNG 扁平 ZIP 打包
│   ├── importer.py                    # 全自动模型导入编排（FGUI 语义点击优先 + 精确 Win32 兜底）
│   └── config.py                      # 配置（白名单/类型/范围校验，环境变量优先）、token
├── profiles/
│   └── resource_import.default.json   # v2 语义导入步骤模板（fgui_click 文字选择器）
└── tests/                             # Lua 5.1 / LuaJIT 双 VM、坐标/FGUI、MCP stdio、鉴权与对话框测试
```

`runtime/` 存放桥文件、截图、渲染后脚本、标定配置以及 `runtime/logs/audit.jsonl` 调用审计日志（已被 `.gitignore` 忽略）。

---

## 2. 环境准备

仓库内 `.venv` 已装好依赖（Python 3.13，`mcp>=1.12.0,<2`，实测 `1.30.0`）。新机器部署：

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
# 如需运行测试：
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

---

## 3. 插入 AI 外壳

### 方式 A：stdio（推荐，AI 外壳自动拉起进程）
`server.py` 会自动把仓库根目录加入 `sys.path`，**AI 外壳的工作目录可以是任意位置**。

在 WorkBuddy 的 `C:\Users\<用户名>\.workbuddy\mcp.json`（或 Claude Desktop 的 `claude_desktop_config.json`、Cursor 的 `mcp.json`）中合并：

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

WorkBuddy 保存后需在「连接器 / 自定义连接器管理」页面顶部点击 **信任（Trust）** 启用。

### 方式 B：Streamable HTTP（带安全鉴权）

```bash
# 本机回环无鉴权（仅 127.0.0.1 本机进程可访问）：
D:\Project\MIINIWORLD\MINIWORLDMCP\.venv\Scripts\python.exe D:\Project\MIINIWORLD\MINIWORLDMCP\server.py --transport streamable-http --host 127.0.0.1 --port 8765

# 生产/远程建议设置 Token（非回环地址如 0.0.0.0 必须设置 Token，否则服务拒绝启动）：
# 设置环境变量 MW_MCP_HTTP_TOKEN=你的密钥 后再启动
```

对应客户端配置：

```json
{
  "mcpServers": {
    "miniworld-http": {
      "type": "http",
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {"Authorization": "Bearer 你的密钥"}
    }
  }
}
```

HTTP 服务自带 **Bearer Token 鉴权 + Host 请求头白名单**（防局域网越权调用与 DNS 重绑定攻击）。

---

## 4. 一次性引导：把 Lua 桥放进地图（只需一次）

1. 调用 `mw_bridge_get_script`（默认 `auto_copy=true` 自动复制到剪贴板，同时写入 `runtime/mw_bridge_rendered.lua`）。
2. 在迷你世界打开 **创作工具 3.0（UGC 3.0）** 地图，点击右上角 **脚本** → 新建/打开 **世界节点脚本**，清空模板代码并 **Ctrl+V** 粘贴。
3. **保存** 并点击 **运行 / 进入游戏**（注意：如果之前粘贴过旧版桥脚本，请用新脚本完整替换一次以启用 FGUI 和坐标功能）。
4. 聊天框出现 `[MiniWorld MCP] 桥接已启动` 后，调用 `mw_ping` 验证，并建议调用 `mw_fgui_probe` 查看当前环境 FGUI/相机/单例支持情况。

通信特性：
- **Beacon 自定位**：沙盒把绝对路径重定向到 `getStdioRoot()` 也能自动找到真实桥目录。
- **过期指令丢弃**：每条指令携带 `deadline_ms` 截止时间，Lua 执行前检查超时直接丢弃（返回 `COMMAND_EXPIRED`），Python 调用结束也会清理索引和文件。
- **心跳存活联动**：等待响应时同步监测 beacon 更新时间，连续超过 15 秒未刷新会提前报离线，不再干等满超时。

---

## 5. 核心设计：四套显式坐标体系（深度底层对齐）

为什么以前的自动化会点歪？本机实测游戏窗口 **DPI = 144（150% 缩放）**，而默认 Python 进程不是 DPI 感知的，系统返回的窗口矩形被缩小了 1.5 倍；此外窗口外框包含标题栏和边框，且旧版坐标直接对应外框左上角。

现在所有坐标都被明确归入以下四个空间之一，**绝不混用**：

| 坐标空间 | 含义与原点 | 适用工具 |
|---|---|---|
| `fgui` | **FGUI 引擎逻辑坐标**。根节点 `GRoot` 的宽高空间（如 1280×720），与 DPI、分辨率无关 | `mw_fgui_find` / `mw_fgui_act` / `mw_fgui_hit` |
| `client_px` | **Win32 客户区物理像素**。原点为客户区左上角（不含标题栏和边框），进程已启用 Per-Monitor DPI V2 | `mw_ui_screenshot` / `mw_ui_click`（默认） |
| `screen_px` | **Windows 屏幕物理像素**。多显示器场景原点在主屏左上角，副屏可为负坐标 | `mw_ui_coord_convert` |
| `world` / `block` | **游戏三维空间**：`world` 为连续浮点坐标（Y 向上，角色脚底高度基准）；`block` 为整数格索引（格中心 = `bx+0.5, by+0.5, bz+0.5`） | `mw_world_coords` / `mw_block_place_blocks` / `mw_axis_marker` |

### 5.1 底层一：FGUI 引擎逻辑坐标与内部点击（最推荐）
通过逆向核实本机 `libMiniBaseEngine.dll` 的 tolua 绑定（注意引擎方法名为小写驼峰）：
- 节点寻址：`localToGlobal` / `globalToLocal` / `getParent` / `getChildAt`（0 基索引）；
- 内部点击：`GRoot:getInputProcessor():simulateClick(node)` —— **在 Lua 引擎内部触发控件点击事件，不经过 Windows 消息队列**，因此：
  - 游戏以管理员权限运行而 AI 外壳不是管理员时，**照样能点**（彻底绕开 UIPI）；
  - 鼠标指针不用真的移过去，不抢占用户鼠标；
- 输入框写入：同时写 `setText` / `setTitle` 和底层 `getFuiInput():setText`，并派发 `UIEventType` 文本变化事件；
- **防误点 `STALE_REF`**：每次执行点击时按 `path`（如 `groot/0/1`）从当前活着的根节点重新解析对象，并核对节点名称——绝不长期缓存引擎对象指针（避免 C++ 对象销毁后悬空指针崩溃），界面变了就明确报 `STALE_REF` 让 AI 重新 `find`；
- **敏感操作守卫**：按钮文字含「购买/充值/支付/删除/发布/退出/清空/销毁/覆盖」等字样，或 `invoke` 危险方法时，必须传 `confirm=true` 才会执行，否则返回 `CONFIRM_REQUIRED`。

### 5.2 底层二：DPI 感知 Win32 客户区物理像素（截图与点击 1:1 闭环）
- MCP 启动时即调用 `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)`，在 150% 缩放下也获取真实物理像素；
- 坐标换算统一基于 `GetClientRect` + `ClientToScreen`（排除标题栏与边框偏移）；
- 截图 `mw_ui_screenshot` 默认截客户区，**截图上的像素坐标 `(px, py)` 直接传给 `mw_ui_click(x=px, y=py, normalized=False, space='client_px')` 就是同一个物理像素**；
- 鼠标注入使用 `SendInput`（`ABSOLUTE | VIRTUALDESK` 正确处理多显示器负坐标），注入后回读 `GetCursorPos` 返回 `actual_client_px` 供 AI 核验是否真正到位；
- 窗口最小化时明确报错（最小化窗口的 `GetWindowRect` 是 `-32000` 伪坐标），不会盲目截图/点击。

### 5.3 底层三：三维世界坐标、相机投影与轴标定
- **投影接口**：核实到客户端 `Camera`（`SandboxCameraObject`）上存在 `WorldToUIPoint` 与 `WorldToViewportPoint`，`mw_world_to_screen` 优先调用它们把世界坐标投到 UI/屏幕坐标；
- **相对偏移定位**：`mw_world_coords(op="relative", forward=3, right=1, up=0)` 以目标角色当前位置为原点、按其水平朝向（自动读取 `GetFaceYaw` 或传入 `yaw_deg`）计算目标点世界坐标和所在方块格；
- **肉眼/AI 可视化标定**：`mw_axis_marker(op="place", length=3)` 在指定位置放置三色轴方块（**白=原点、红=+X、绿=+Y 高度、蓝=+Z**），用来直观确认模型尺寸、脚底对齐和挂点偏移是否正确；用完调用 `mw_axis_marker(op="clear", group_id=...)` 一键清除（只清除本工具放置的标记块）。

### 5.4 坐标互转
调用 `mw_ui_coord_convert(x, y, space="fgui" | "client_px" | "screen_px")` 会返回同一目标点在三个坐标空间下的完整数值、根节点逻辑尺寸、客户区尺寸和屏幕原点偏移。

---

## 6. 外部 3D 模型全自动导入流程

核心工具：`mw_model_import_auto(input_path, apply_after=true)`。

1. **离线转换打包**：`.glb` / `.obj` 生成扁平 `<base>.obj` + `<base>.png` ZIP（对象名一致、UV `1-v`、高度自动缩放、脚底对齐 `y=0`）；`.fbx`（PC UGC3.0 1.43+）直接返回原文件路径。
2. **Lua 内部导入探测**：探测运行时是否直接暴露模型导入绑定。
3. **FGUI 语义优先导入（v2）**：默认 `profile` 使用 `action="fgui_click", text="资源库" / "模型" / "新建" / "导入"` 步骤。即使 profile 未标定（`calibrated=false`），只要 FGUI 在线，MCP 就会**轮询界面树直到按钮文字出现再内部点击**——找不到按钮就安全停下并返回 `need_ui_steps` 和截图，**绝不盲点未知坐标**；仅在已标定或显式传入 `ui_steps` 时才启用 Win32 像素兜底。
4. **原生文件对话框自动填路径**：`WM_SETTEXT` + `BM_CLICK`（注意：系统对话框属于 OS 进程，若游戏是管理员权限运行，这一步仍需管理员权限，或 FGUI 直接调内部确认回调绕过系统对话框）。
5. **资源 ID 捕获与 Lua 验证**：磁盘目录差异扫描 + 剪贴板复制，生成候选模型串并用 `Actor:ChangeCustomModel` 在 Lua 里逐个验证，找到可用串后按 `apply_after` 挂载到指定 `target`。

进阶资产化：可用 `mw_official_tool(module="luascript.ugc.mcp.tools.AssetCreationTools", ...)` 或 `ResourceAssetTools` 尝试调用客户端内置官方 Lua 资源模块（仅允许 `luascript.` 前缀模块，模块不存在时返回 `TOOL_UNAVAILABLE`）。

---

## 7. 结果契约、权限与安全规则

### 7.1 结果契约
- 所有工具都声明了 **MCP `ToolAnnotations`**（`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`），AI 外壳可据此对只读工具自动放行。
- 权威数据在 **`structuredContent`**；文本块（`content`）在结果过大（默认超过 4000 字符）时自动转为**摘要+预览**，防止撑爆模型上下文（完整脚本等大字段不放进文本块，只放 `script_path` 或 `structuredContent`）。
- **业务失败**（参数错误、找不到控件、`CONFIRM_REQUIRED`、`STALE_REF`）：`isError=false`、`success=false` / `ok=false`，附带结构化 `error: {code, message, outcome, retryable}`。
- **传输/超时**：
  - `BRIDGE_OFFLINE`：返回 `offline=true` 和 `mw_bridge_get_script` 指引，`isError=false`；
  - `TIMEOUT`：`isError=true`，`error.code="TIMEOUT"`、`outcome="unknown"`、`retryable=false`——表示游戏可能已经执行了该指令，**重试非幂等操作（如生成预制体）前必须先查状态，避免重复生成**。
- **审计日志**：每次工具调用记录一行 JSON 到 `runtime/logs/audit.jsonl`（时间、工具名、结果、耗时），可通过配置 `audit_log: false` 关闭。

### 7.2 高权限操作 `confirm` 守卫（注意：行为有更新）
- `mw_lua_exec`：必须传 `confirm=true`，否则返回 `CONFIRM_REQUIRED`（防止提示词注入直接执行任意代码）。
- `mw_model_recover`（恢复初始外观）：必须传 `confirm=true`。
- FGUI 敏感词按钮点击 / 危险 `invoke`：必须传 `confirm=true`。

### 7.3 Windows UIPI 权限与坐标的影响对比
游戏进程（`WinPlayer`）以管理员权限运行、而 MCP 以普通权限运行时：

| 功能 | 是否受 UIPI 影响 |
|---|---|
| Lua 文件桥全部指令、**FGUI 引擎内 `simulateClick` 点击与输入** | **完全不受影响** |
| 离线模型打包转换 | **完全不受影响** |
| Win32 客户区截图 `mw_ui_screenshot` | 通常可用（需要窗口非最小化） |
| Win32 鼠标 `mw_ui_click` | 可能无效或被拦截 |
| 向游戏弹出的原生文件对话框发消息 | 会被拦截，需管理员权限 |

**建议**：模型导入 UI 导航优先走 FGUI 内部点击；只有当弹出的系统文件对话框也被权限拦截时，才需要以管理员身份运行 AI 外壳，或取消游戏“以管理员身份运行”的兼容性勾选。

### 7.4 配置与环境变量
优先级：**环境变量 > `runtime/config.json`（`mw_update_config` 写入） > 默认值**。

- 环境变量：`MW_BRIDGE_DIR`、`MW_GAME_DATA_DIR`、`MW_GAME_INSTALL_DIR`、`MW_MCP_HTTP_TOKEN`。
- `mw_update_config` 只接受白名单键（`bridge_dir`、`poll_interval`、`command_timeout`、`batch_per_tick`、`window_title`、`window_process_names`、`game_data_dir`、`game_install_dir`、`profile_path`、`http_token`、`audit_log`、`result_summary_chars`），并严格校验类型与数值范围，未知键直接报错拒绝。

---

## 8. 全部 42 个 MCP 工具分类速查

- **桥接与环境（6）**：`mw_bridge_status`、`mw_bridge_get_script`、`mw_ping`、`mw_lua_exec`、`mw_probe_environment`、`mw_probe_lua_import_bindings`
- **FGUI 引擎内 UI（5）**：`mw_fgui_probe`、`mw_fgui_snapshot`、`mw_fgui_find`、`mw_fgui_hit`、`mw_fgui_act`
- **视觉与坐标转换（4）**：`mw_ui_screenshot`、`mw_ui_shot`（支持 `mark_text` 画编号框）、`mw_ui_coord_convert`、`mw_world_to_screen`
- **三维坐标与建造（7）**：`mw_player_get_pos`、`mw_player_teleport`、`mw_spawn_prefab`、`mw_block_place_blocks`、`mw_job_status`、`mw_world_coords`、`mw_axis_marker`
- **模型与道具（7）**：`mw_model_set`、`mw_model_recover`、`mw_model_attach`、`mw_model_remove_part`、`mw_model_play_anim`、`mw_item_add_part`、`mw_item_del_part`
- **外部模型导入与官方模块（5）**：`mw_model_prepare_package`、`mw_model_import_auto`、`mw_model_discover_candidates`、`mw_save_import_profile`、`mw_official_tool`
- **Win32 交互与配置（8）**：`mw_ui_click`、`mw_ui_hotkey`、`mw_ui_type_text`、`mw_ui_fill_file_dialog`、`mw_ui_list_windows`、`mw_notify`、`mw_get_config`、`mw_update_config`

---

## 9. 运行测试

```bash
cd /d D:\Project\MIINIWORLD\MINIWORLDMCP
.venv\Scripts\python.exe -m pytest tests -p no:faulthandler -v
```

测试覆盖（当前 **15 项全部通过**）：
- **Lua 5.1 / LuaJIT 2.1 双 VM**：基础桥指令、分帧方块、沙盒路径重定向自动定位；以及 FGUI 语义查找、`simulateClick` 内部点击、敏感词守卫、输入框写入、`STALE_REF` 防误点、`fgui ↔ client_px ↔ screen_px` 双向坐标换算闭环、`world/block` 中心偏移与相对朝向计算、相机投影、轴标定块放置与清除、指令 `deadline_ms` 过期丢弃。
- **MCP stdio 真握手**：任意 cwd 启动、工具注解齐全、`structuredContent` 与文本摘要分离、`confirm` 守卫、离线桥结构化返回。
- **安全与几何**：DPI 感知启用、非最小化窗口客户区换算一致性、配置白名单与范围校验、环境变量覆盖、HTTP 非回环拒绝裸奔、`Bearer` 中间件 401/403/200 分支（另实测了带 Token 的真实 HTTP 握手）。
- **Windows 原生文件对话框** 与 **GLB/OBJ/FBX 打包**测试。
