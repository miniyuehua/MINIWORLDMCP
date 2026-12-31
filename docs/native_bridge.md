# 原生桥（native bridge）：进程内 DLL + 结构化端口

> 目的：7800 官方 MCP 只暴露编辑器数据模型，读不到 Lua 运行时状态。原生桥把一个小型 x64 DLL 映射进 `MiniGameApp.exe`，
> 捕获游戏自己的 `lua_State*`，在游戏 UI 线程执行 Lua 并通过 `127.0.0.1:7801` 同步返回**完整结构化 JSON**。
> 仅用于开发者 / 编辑模式（本插件为 3D 场景置入流程服务，不触碰反作弊对抗场景）。
> 真机实测：2026-12-31，游戏进程加载了 ACE 反作弊（`ace-base64.dll`、`vmprotectsdk64.dll`）与 `lua51.dll`。

---

## 1. 组件

| 组件 | 位置 | 职责 |
|---|---|---|
| 原生桥 DLL | `minworld_mcp/native/mw_bridge.cpp` → `minworld_mcp/native/mw_bridge.dll`（随包资源） | IAT hook 捕获 `lua_State*`；子类化主窗口 WndProc + `WM_APP` 消息把 Lua 执行调回游戏 UI 线程；HTTP 服务只绑 `127.0.0.1:7801`，请求需 `X-MW-Token`；导出 `MwBridgeHookProc` 与 `MwBridgeSetConfig` |
| 提权注入助手 | `minworld_mcp/native_helper.py`（由 `tools/start_native_bridge_admin.bat` 启动；pip 安装后由 `launchers.py` 生成到 `<runtime>/tools`） | 管理员权限 TCP 服务（白名单操作）；执行三级注入链；通过 `MwBridgeSetConfig` 传入配置路径；自更新 `reload`；诊断 `modules/probe/hijack` |
| 客户端 | `minworld_mcp/native_bridge.py` | 读 `runtime/native_bridge.json`（端口 + 随机 token），访问 `/health` `/state` `/modules` `POST /lua`；`mw_lua_run` 优先走这里 |
| MCP 工具 | `minworld_mcp/server.py` | `mw_native_status` / `mw_native_inject` / `mw_native_modules` / `mw_native_lua` |

DLL 构建（本机 `C:\msys64\ucrt64\bin\clang++.exe`，产物仅依赖系统 DLL）：

```bash
# 在仓库根目录执行（产物随包分发，由 setuptools package-data 一并打包进 wheel）
clang++ -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static \
  -o minworld_mcp/native/mw_bridge.dll minworld_mcp/native/mw_bridge.cpp -lws2_32 -luser32 -lpsapi
```

---

## 2. 游戏侧防护与注入链演进（真机实测结论）

`MiniGameApp.exe`（x64）以 High IL 运行并加载 ACE；普通权限 `OpenProcess` 报 error 5，所以注入必须由管理员助手执行。
提权助手按顺序尝试三条加载路径，全部失败时落到手动映射：

| 步骤 | 方法 | 真机现象 |
|---|---|---|
| ① | 远程线程 `kernel32!LoadLibraryW` | 线程退出码 `0xFFFFFFFF`（被 ACE 拦截；正常失败应是 `0`） |
| ② | 远程 stub 调 `ntdll!LdrLoadDll` | 返回 `NTSTATUS=0` 但 `BaseAddress=0xDEADC0DE`（伪造成功、占位句柄；不是页对齐，判为失败） |
| ③ | `SetWindowsHookEx(WH_GETMESSAGE)` 走系统加载器 | 钩子句柄返回成功，但目标模块表无 `mw_bridge`，钩子 DLL 未被加载 |
| ④ | **手动映射 + 线程劫持（可用）** | `method=ManualMap, relocated=true, imports=151, tls_callbacks=1, via=thread_hijack`，7801 就绪 |

此外 `CreateRemoteThread` 本身也被 ACE 处理：用 `probe` 操作在目标进程内写一条“写标记”的 stub 再远程起线程，返回
`exit_code=0xDEADC0DE` 且标记未写入 —— 线程根本没有执行，ACE 用固定退出码替换了远程线程。

### 2.1 手动映射（`_inject_via_manual_map`）

1. **解析 PE**：校验 x64 PE32+；取 `ImageBase`、`SizeOfImage`、入口 RVA、节表、导入表（dir 1）、重定位表（dir 5）、TLS（dir 9）。
2. **解析导入**：在助手进程内 `LoadLibraryW` 各依赖 DLL（系统 DLL 每启动周期基址各进程共享）并 `GetProcAddress` 全部 151 个函数，
   把解析出的 VA 直接写入映像的 IAT 槽。
3. **写入映像**：`VirtualAllocEx` 优先申请首选基址（`0x39f680000`）；首次注入时该基址已被占则退回任意地址并应用 544 条 DIR64 重定位。
   按节复制头部/节数据，并按节属性 `VirtualProtectEx`（代码 RX / 数据 RW / 只读 R）。
4. **入口执行（线程劫持）**：`CreateRemoteThread` 不可用，改为挂起游戏 UI 线程（`EnumWindows` 找可见顶层窗口所属线程），
   `GetThreadContext` 保存完整上下文，把 `RIP` 指向 stub 页后再 `ResumeThread`。
   stub 逻辑：
   - `pushfq` + 保存全部 15 个通用寄存器；
   - `and rsp,-16` + `sub rsp,0x20` 保证调用对齐与 shadow space；
   - 依次调用 TLS 回调（`0x20350`，`__dyn_tls_init`）与入口点 `DllMainCRTStartup(base, DLL_PROCESS_ATTACH, NULL)`；
   - 恢复 `rsp`、按逆序 `pop` 全部寄存器与标志，最后通过内联 `jmp qword [rip+0]` 跳回保存的原 `RIP`（不占用任何寄存器）。
5. **入口返回**后 `DllMain` 已建好 `init_thread`（安装 IAT hook、子类化窗口、启动 HTTP 服务）；助手轮询 7801 确认就绪。

> **配置路径可移植（无编译期绝对路径）**：手动映射的模块不在 PEB 加载器链表里，`GetModuleFileNameA(g_self)` 会失败。
> 助手在 stub 调用入口点之前，先取 `MwBridgeSetConfig` 的导出 RVA 并调用它把 `<runtime>/native_bridge.json` 路径写入 DLL 的静态缓冲
> （该导出不依赖 CRT，可在 `DllMainCRTStartup` 之前安全调用）。
> DLL 侧配置发现顺序：显式注入路径 → `MW_BRIDGE_CONFIG` → DLL 同目录 → 宿主 EXE 目录（`native_bridge.json` / `native\native_bridge.json`）
> → `%LOCALAPPDATA%\MiniWorldMCP\native_bridge.json` → `%TEMP%\MiniWorldMCP\native_bridge.json` → 当前目录。
> 助手同时把配置镜像写到 `%LOCALAPPDATA%\MiniWorldMCP\native_bridge.json` 作为便携兜底；不再写入包目录（安装后可能只读）。
> 助手在只做钩子注入时才 `LoadLibrary` 本 DLL（`is_game_process()` 检查目标进程名，非 `MiniGameApp.exe` 时 DllMain 休眠），
> 因此原地重编译 DLL 前只需 `reload` 助手释放文件锁。

---

## 3. DLL 能力

- **捕获 `lua_State*`**：对每个加载了 `lua51.dll` / `luajit.dll` 的模块做 IAT hook（`lua_pcall`、`luaL_loadstring`、
  `luaL_loadbuffer`、`lua_resume`、`lua_gettop`），首次调用即记录 `lua_State*`。
- **线程安全执行**：捕获到主窗口后子类化 `WndProc`；`POST /lua` 通过 `WM_APP` 消息把请求投递到游戏 UI 线程执行
  `loadbuffer` + `pcall`，结果序列化为 JSON（多返回值、表递归深度≤3/表项≤50、`userdata/function` 转类型名）。
- **HTTP 端点**（只监听 `127.0.0.1:7801`，除 `/health` 外均需 `X-MW-Token`）：
  - `GET /health` → `{ok, pid, port, lua_state, lua_calls, hwnd, uptime_ms, token_required}`
  - `GET /state`、`GET /modules`、`POST /lua {"code": "...", "timeout_ms": 5000}`
- **注入自检**：`/modules` 显示游戏进程加载的 193 个模块；手动映射的 DLL 不会出现在该列表，属预期。

---

## 4. 安全边界

- **助手**：`127.0.0.1` 随机端口 + 每次启动随机 192-bit Token（`runtime/native_helper.json` 限当前用户 ACL）；
  操作白名单 `ping / status / inject / shutdown / modules / reload / probe / hijack`；不接受任意命令。
- **DLL 白名单**：`inject` 只允许固定的随包路径 `minworld_mcp/native/mw_bridge.dll`（SHA-256 随结果返回）；目标进程名必须精确等于 `MiniGameApp.exe`。
- **自更新**：`reload` 由提权父进程以 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` 直接派生新助手（继承管理员令牌，无需再 UAC）。
- **原生桥端口**：只绑回环、必须 Token；DLL 不做文件/网络外连，不读写磁盘（除配置/日志路径外）。
- **UAC 流程**：用户双击 `tools/start_native_bridge_admin.bat`（按 `%~dp0` 定位，可随仓库放到任意路径/盘符）→ 同意 UAC；之后本会话内无需再操作。pip 安装场景由 `launchers.ensure_launcher_bat("native_helper")` 生成到 `<runtime>/tools/`。

---

## 5. 使用流程

1. 启动游戏（开发者/编辑模式，打开地图进入编辑态），确认 `mw_7800_status` 可达。
2. 双击 `tools/start_native_bridge_admin.bat`（或 `mw_native_status()` 错误提示中给出的生成路径），UAC 点“是”（每会话一次；`mw_native_status().helper.running == true`）。
3. 调用 `mw_native_inject()`（或 `mw_native_status()` 看 `ready`）：助手执行 ①②③④ 链并返回结果。
4. `mw_native_status()` → `bridge.lua_state == true` 即就绪：
   - `mw_native_lua("return World ~= nil", confirm=True)`
   - `mw_lua_run(code, confirm=True)` 自动走原生桥同步读回；桥不在线时回退 7800 提交式。

**实测样例**

```json
// mw_native_inject 结果（节选）
{"method": "ManualMap", "base": "0x7f0000", "relocated": true, "via": "thread_hijack",
 "tid": 32252, "orig_rip": "0x7ffcf04b79ac", "tls_callbacks": 1, "imports": 152, "config_via_export": true,
 "bridge_reachable": true, "loaded": true}

// mw_lua_run("return 1+1, 'hello', {a=2}", confirm=True)
{"ok": true, "count": 3, "results": [2, "hello", {"a": 2}], "via": "native_bridge", "success": true}

// mw_native_lua("local c=0 for k in pairs(World) do c=c+1 end return c", confirm=True)
{"ok": true, "count": 1, "results": [461], "via": "native_bridge"}
```

---

## 6. 诊断操作（仅助手内部）

| 操作 | 用途 |
|---|---|
| `modules` | 列出游戏已加载模块（名称/基址/大小），确认 `lua51.dll`、`ace-base64.dll`、`ucrtbase.dll` 等 |
| `probe` | 远程线程探针：在目标进程写标记 stub 并 `CreateRemoteThread`，确认是否被执行（ACE 下结果为 `0xDEADC0DE` + 标记未写） |
| `hijack` | 线程劫持探针：挂起 UI 线程 → 改 RIP 写标记 → 跳回（寄存器保存/恢复），确认 `SetThreadContext` 可用 |
| `reload` | 助手从磁盘源码热重载（子进程继承管理员令牌，无需 UAC） |
