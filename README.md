# MiniWorld MCP（迷你世界纯 API 自动化 MCP Server）

面向智能体自动建图、模型导入与场景控制的标准 **Model Context Protocol（MCP）** 服务端（支持 `stdio` 与 `streamable-http`），可直接接入 WorkBuddy、Claude Desktop、Cursor 等 MCP 客户端。

当前版本 **0.8.0**，原生桥 **`mw_bridge.dll` v2.7.7**（进程内注入，监听 `127.0.0.1:7801` + 隔离会话助手库 `native_stdlib.lua` 1.4.1），默认暴露 **45 个分层工具：37 个纯 API 主链 + 2 个门控应急 FGUI 备选（T2）+ `mw_brief` 决策证据包（T0）+ 2 个 T3 深层原生逃生舱 + `mw_toolset` 运行时工具面管理（b 路线：轻任务 compact 档省 83% 描述 token）+ `mw_plan` Plan IR 执行引擎 + `mw_plan_student` D1 蒸馏学生提案者（纯 numpy，毫秒级 plan 草案）**（分层模型与证据先行纪律见 `docs/skills/README.md`）。

> **架构与能力纪律（2027-01-01 收敛）**：
> - **单一主通道**：只走 **7801 原生桥**在游戏主 LuaJIT 状态同步执行 Lua 并回读结构化结果，或走带准入护栏的 C++ 原生端点（如槽 85 批量写块）。
> - **已删除的低能/重复能力**：FGUI/Win32 点击与文件对话框导入链（`importer.py`、`import_events.py`）、三套重复的 7800 HTTP 客户端（`official_bridge.py`、`official_mcp.py` 及 `mw_7800_*` / `mw_official_mcp_call`）、无返回值的 7800 Lua 盲发回退、裸内存/盲虚表探针 MCP 包装均已删除（详见 `docs/capability_index.md` §5）。
> - **应急 UI 备选通道（2027-01-01 按用户指令适应性保留）**：FGUI 语义自动化以门控备选形式保留在 `minworld_mcp/ui_fallback.py`，暴露 `mw_ui_tree_probe`（只读诊断）与 `mw_ui_fallback`（写操作）。**仅当纯 API 完全失效或等待超时后使用**：强制 `confirm=True` + 非空 `reason` 审计，环境变量 `MW_UI_FALLBACK=0` 可整体停用；语义选择器（按钮文字/名称/类名/路径）优先，盲坐标仅作步骤内显式 fallback。
> - **游戏安全与反作弊边界**：仅用于开发者/编辑模式。桥只绑回环地址、使用随机 Token 鉴权、有指令计数超时护栏与槽位白名单；提权注入需用户显式运行提权脚本并同意一次 UAC。不对外连、不绕过反作弊。
> - **知识红线**：新取得的函数联系必须登记 `docs/function_links_registry.md`；动手反汇编前先查该表与 `runtime/lua_bindings.csv`，严禁重复逆向已有成果。

---

## 1. 文档导航（找什么看哪里，别在一堆文档里迷路）

| 你要查什么 | 权威入口（路径固定，优先看这几份） |
|---|---|
| **当前任务进度 + 42 个工具索引表 + Python/离线工具签名与路径** | **`docs/capability_index.md`**（由 `python tools/build_capability_index.py` 自动生成；机器可读版 `runtime/capability_index.json`） |
| **官方未公布的高价值资产**（ZipCrypto 密码与包格式、Lua↔C 绑定、槽 85/128、未公开 API、自定义 LuaJIT FR2 opcode） | **`docs/high_value_knowledge.md`** |
| **版本更新后快速重算路线、方法论与工具** | **`docs/version_rebase_playbook.md`**（一键工具 `tools/version_rebase.py`） |
| **全量函数联系、精确栈参数/寄存器/行号与证据** | `docs/function_links_registry.md` |
| **路线 C 阶段进度与 REA 台账** | `docs/route_c_progress.md` 与 `runtime/route_c_progress.json` |
| 桥协议端点细节与注入机制 | `docs/native_bridge.md`（工具列表快照以 `capability_index.md` 为准） |
| BlockOperation 方块写链路与寿命工程 | `docs/blockop_re.md`、`docs/longevity.md` |
| 早期 7800 / IO 可行性探索记录 | 已在文件顶部标注「历史归档」保留备查，**非主链路** |

---

## 2. 核心能力（主链全部纯 API，零 UI 点击、零文件对话框、零云上传审核；另含门控应急 UI 备选）

1. **路线 C 本地模型导入（`mw_model_import`）**：输入 `.obj` 或 `.glb` → 离线规范化为官方 OBJ 包（根目录 `body.obj` + `body.png`）→ `mrm:EncryptFile` 官方 ZipCrypto 加密（密码与离线验证见高价值资产册）→ `curMap:AddNewResource(needUpload=false)` 本地零上传注册 → 生成 `UGCObj_<logicId>` 挂载并用真实组件 `cmp` 校验 `submesh/matcount/finished`（防默认兜底网格误判）。支持内容哈希缓存命中跳过打包；配套 `mw_model_local_remove`（安全删除本地资源）、`mw_asset_registry`（查缓存）、`mw_model_set` / `mw_model_recover`。
2. **方块与场景建造**：`mw_block_place_blocks` / `mw_block_get` / `mw_block_remove_blocks`（纯 Lua 服务 API + 回读校验）；`mw_native_block_write`（C++ `/block_write` 槽 85 批量高速写，受 `slot_policy` 白名单护栏保护）；`mw_scene_commit`（批量写块 + 模型挂载 + 传送一次声明式提交）。
3. **会话与开图**：`mw_game_launch`（走 `MicroMiniNew.exe` 正确启动链）、`mw_local_maps`、`mw_open_map`（`WorldArchiveMgr:requestEnterWorld` API 直进编辑态）、`mw_game_state`、`mw_player_teleport`。从冷启动一键完成拉起+登录+进图用 `python -m minworld_mcp.session_bootstrap <worldid>`（实测约 45.5s）。
4. **Lua 与官方模块**：通用执行唯一入口 `mw_lua_exec(code, session=..., confirm=True)`（另有持久 REPL `mw_native_session`、批处理 `mw_native_batch`、条件等待 `mw_native_wait`）；官方编辑器能力用 `mw_official_tool` 经 7801 直调游戏内 `luascript.ugc.mcp.tools.*` 模块，**无需 7800 HTTP 服务**。
5. **应急 UI 备选（仅纯 API 完全失效或等待超时后使用）**：`mw_ui_tree_probe`（只读语义探测 FGUI 树，判断备选通道是否可行，可附 Set-of-Mark 标注截图）与 `mw_ui_fallback`（门控执行 fgui_click/fgui_wait/fgui_set/fill_file_dialog/Win32 显式兜底步骤）。强制 `confirm=True` + 非空 `reason` 审计，`MW_UI_FALLBACK=0` 整体停用；语义选择器优先、盲坐标仅显式 fallback，正常业务永远走纯 API。

---

## 3. 环境安装与接入 AI 外壳

```bash
cd <repo>
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 测试依赖（pytest / lupa 等）
.venv\Scripts\python.exe -m pip install -e .
```

- **离线反汇编 / 版本重算工具**额外需要 `capstone`（本机系统 Python 已装，用系统 `python` 运行 `tools/version_rebase.py` 等，仓库 `.venv` 默认不含 capstone）。
- 打包 wheel：`python -m pip wheel --no-deps -w dist .` → 生成 `py3-none-win_amd64` 标签（含 x64 DLL 与 Win32 依赖，不能打纯 py3-none-any），安装后在任意 cwd（含中文目录）可导入。

### stdio 接入（推荐）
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
也可在 `command` 指定仓库 `.venv/Scripts/python.exe`、`args` 指定 `["<repo>/server.py"]` 或 `["-m", "minworld_mcp"]`。在 WorkBuddy 保存后需到连接器管理页点 **信任（Trust）**。

### Streamable HTTP（可选）
```bash
python -m minworld_mcp --transport streamable-http --host 127.0.0.1 --port 8765
```
非回环绑定必须配置 `MW_MCP_HTTP_TOKEN`（自带 Bearer 鉴权与 Host 白名单）。

---

## 4. 原生桥上线与运行目录隔离（重要机制）

- **启动链**：桌面/微端外壳 `MicroMiniNew.exe` → `iworldpc.exe`（携带登录 `baseinfo`）→ `MiniGameApp.exe`（High IL，加载 ACE）。**严禁裸启 `MiniGameApp.exe`**（缺登录参数会卡在「更新出错 1225」弹窗且 Lua 状态永不建立）。
- **自动注入**：用户同意一次 UAC 运行提权助手（`tools/start_native_bridge_admin.bat` 或工具调用触发 `auto_inject`）后，`mw_bridge.dll` 在游戏重启后会自动重注入，`lua_State` 由桥的 IAT hook 每帧自动捕获（不再依赖 7800 触发）。Lua 敏感调用要求 `lua_tid == hwnd_tid`。
- **桥 DLL 重编**（修改 `mw_bridge.cpp` 后）：
  ```bash
  clang++ -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static \
    -o minworld_mcp/native/mw_bridge.dll minworld_mcp/native/mw_bridge.cpp -lws2_32 -lpsapi
  ```
- **跨运行目录便携镜像**：提权助手与 MCP 若 `MW_RUNTIME_DIR` 不同，助手会把 `native_bridge.json`/`native_helper.json` 镜像到 `%LOCALAPPDATA%\MiniWorldMCP\`，客户端自动读取镜像找到桥。
  **隔离守卫**：一旦环境变量 `MW_RUNTIME_DIR` 被**显式设置**（如测试、隔离沙盒），客户端只读写该目录，绝不读共享镜像、绝不误连真实游戏。测试由 `tests/conftest.py` 统一隔离。

常用环境变量：`MW_RUNTIME_DIR`（运行时目录+显式隔离）、`MW_GAME_INSTALL_DIR`（游戏目录覆盖）、`MW_GAME_DATA_DIR`（数据目录覆盖，默认 `%APPDATA%/miniworddata112/data`）、`MW_AUTO_INJECT=0`（关闭自动注入）、`MW_MCP_HTTP_TOKEN`（HTTP 鉴权）。

---

## 5. 测试与提交前检查

```bash
# 全量单测（.venv，自动隔离真实游戏桥）
./.venv/Scripts/python.exe -m pytest tests/ -q
# 若改过工具列表或工具签名，重新生成索引并校验一致
python tools/build_capability_index.py
python tools/build_capability_index.py --check
```
