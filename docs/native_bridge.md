> **维护说明（2027-01-01）**：本文的桥协议、端点、注入机制与 clang++ 构建命令持续有效；但文内 §1 的 MCP 工具列表是早期版本快照。当前默认 MCP 工具集为 **37 个纯 API 高价值工具**，准确清单以自动生成的 `docs/capability_index.md` 为准；旧 `mw_native_lua`/`mw_7800_*` 等工具包装已删，通用 Lua 统一走 `mw_lua_exec`。

# 原生桥（native bridge）：进程内 DLL + 结构化端口

> 目的：7800 官方 MCP 只暴露编辑器数据模型，读不到 Lua 运行时状态。原生桥把一个小型 x64 DLL 映射进 `MiniGameApp.exe`，
> 捕获游戏自己的 `lua_State*`，在游戏 UI 线程执行 Lua 并通过 `127.0.0.1:7801` 同步返回**完整结构化 JSON**。
> 仅用于开发者 / 编辑模式（本插件为 3D 场景置入流程服务，不触碰反作弊对抗场景）。
> 真机实测：2026-12-31，游戏进程加载了 ACE 反作弊（`ace-base64.dll`、`vmprotectsdk64.dll`）与 `lua51.dll`。

---

## 1. 组件

| 组件 | 位置 | 职责 |
|---|---|---|
| 原生桥 DLL | `minworld_mcp/native/mw_bridge.cpp` → `minworld_mcp/native/mw_bridge.dll`（随包资源） | 协议 **v2.5**：IAT hook 捕获 `lua_State*`；子类化主窗口 WndProc + `WM_APP` 消息把 Lua 执行调回游戏 UI 线程；每连接一线程 + 任务队列；内存日志环、命名会话、批处理、API 反射、链式 hook 墙钟超时保护；**状态流**（`/stream` 长轮询、`/watch` `/unwatch` 探针、`/wait` 条件等待）；**运行时功能开关**（`GET/POST /config`，侧车持久化，禁用端点 403）；JSON 转义还原 + UTF-8/CJK 路径 `_wfopen` + `inf/NaN` 安全序列化；HTTP 只绑 `127.0.0.1:7801` 并校验 `X-MW-Token`；导出 `MwBridgeHookProc` 与 `MwBridgeSetConfig` |
| 提权注入助手 | `minworld_mcp/native_helper.py`（由 `launchers.resolve_launcher_bat("native_helper")` 生成的 `<runtime>/tools` 启动器或 `tools/` 脚本启动） | 多线程管理员 TCP 服务（`ThreadingMixIn` + `op_lock` 串行化 inject/hijack/reload，ping 不被长注入阻塞）；白名单操作；三级注入链 + 手动映射；`MwBridgeSetConfig` 传配置路径；`reload` 精确匹配新子进程 pid 免 UAC 自更新 |
| 客户端 | `minworld_mcp/native_bridge.py` | 读 `runtime/native_bridge.json`（并在未显式设置 `MW_RUNTIME_DIR` 时回退 `%LOCALAPPDATA%\MiniWorldMCP` 便携镜像）连接桥与助手；401/403 与不可达自动切换候选配置；`health/capabilities/logs/stream/watch_list/watch_add/watch_remove/wait/api/lua/batch/reset_session/log_event/clear_logs` |
| 高层动作层 | `minworld_mcp/native_ops.py` + `resources/native_stdlib.lua`（**1.4.1**） | Python 动作与 FGUI/方块/坐标动作 → 隔离会话 `__mw` 中的 `__MW.dispatch(op, params)`；版本守卫不一致或会话丢失自动重部署重试；方块分块任务 `job_status`、`requested_total/truncated`；`NativeBridgeAdapter` 供 `fgui_client`/`importer`/`mw_ui_shot` 复用 |
| MCP 工具 | `minworld_mcp/server.py` | 原生桥工具 18 个：`mw_native_status` / `mw_native_inject` / `mw_native_modules` / `mw_native_lua` / `mw_native_capabilities` / `mw_native_session` / `mw_native_batch` / `mw_native_logs` / `mw_native_clear_logs` / `mw_native_log_event` / `mw_native_api` / `mw_native_stream` / `mw_native_watch` / `mw_native_wait` / `mw_local_maps` / `mw_open_map` / `mw_game_state` / `mw_mcp_audit_log`；既有玩法工具（`mw_ping` / `mw_player_*` / `mw_block_place_blocks` / `mw_block_get` / `mw_block_remove_blocks` / `mw_model_*` / `mw_item_*` / `mw_notify` / `mw_spawn_prefab` / `mw_probe_*`）在桥在线时优先走原生通道 |

DLL 构建（本机 `C:\msys64\ucrt64\bin\clang++.exe`，产物仅依赖系统 DLL）：

```bash
# 在仓库根目录执行（产物随包分发，由 setuptools package-data 一并打包进 wheel）
clang++ -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static \
  -o minworld_mcp/native/mw_bridge.dll minworld_mcp/native/mw_bridge.cpp -lws2_32 -lpsapi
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

## 3. DLL 能力（协议 v2.7.2，`protocol=2`）

- **捕获 `lua_State*`**：对每个加载了 `lua51.dll` / `luajit.dll` 的模块做 IAT hook（`lua_pcall`、`luaL_loadstring`、
  `luaL_loadbuffer`、`lua_resume`、`lua_gettop`），首次调用即记录 `lua_State*`；不同 `lua_State` 指针按 ≤8 个去重计数，`capture` 事件节流至最多 1 条/秒（v2.2 修复游戏多状态切换时每帧刷屏，曾累积 155k 条 / 25MB 日志）。注入后 `watch_thread` 每 500ms 重试安装 hooks（最长 5 分钟、幂等跳过已挂钩槽位），
  因此**不再需要用 7800 触发一次脚本执行**即可自动捕获状态（`ensure_injected` 仅在等待超时后把 7800 作为可选兜底）。
- **线程安全执行**：捕获到主窗口后子类化 `WndProc`；`POST /lua` 通过任务队列 + `WM_APP` 把请求投递到游戏 UI 线程执行
  `luaL_loadbuffer` + `pcall`。HTTP 服务为**每连接一线程**，Lua 运行期间 `/health`、`/logs` 等只读端点仍可毫秒级响应（实测慢 Lua 期间 2ms）。
- **结果 JSON 化（v2.3 加固）**：多返回值；表递归深度 ≤4、每表最多 80 项；**键恰好为 1..n 连续整数的表输出为 JSON 数组**（混合/键值表保持对象，不丢键）；`userdata/function` 转类型名；非有限浮点（`math.huge`、`-math.huge`、`NaN`）经 `std::isfinite` 分别序列化为 `"inf"` / `"-inf"` / `null`（v2.2 会输出非法 JSON `inf` 并对 `(long long)inf` 强转触发 UB）。
- **Lua 超时保护（v2.2 修复）**：执行前用 `lua_gethook/gethookmask/gethookcount` 保存游戏自身 hook，把自身 `lua_sethook` 设为 `prev_mask | LUA_MASKCOUNT`（每 20000 条指令检查一次墙钟 deadline），超时抛出 `mw_bridge: lua execution timeout` 并返回 `stage:"timeout"`；未超时时按原 mask/event 将事件转发给游戏 hook，执行结束恢复原 hook/mask/count。v2.1 的 `p_lua_gethook(L)==nullptr` 条件会直接跳过护栏，已有 hook 的 `while true do end` 可永久占住 UI 线程；v2.2 已消除该绕过。
- **命名会话（隔离环境）**：`session` 参数指定环境名，环境表存于 Lua registry（`__MW_SESSIONS[name]`，元表 `__index=_G`），
  变量/函数跨调用持久、会话间隔离、**不写入 `_G`/地图存档**。
- **批处理**：`POST /batch` 一次往返在同一 UI 线程调度内顺序执行最多 32 段 Lua，逐条返回 `{label?, ok, count, results, elapsed_ms}`；单条失败不影响后续。
- **日志环（可查询）**：内存保留最近 2048 条操作记录，`seq` 递增游标分页；每条 `{seq, ts(ms), level, event, msg, detail, elapsed_ms}`。
  事件类型：`bridge`（启动）、`net`（监听/绑定）、`capture`（lua_State 捕获）、`lua`（每次执行：结果摘要/错误/代码摘要/耗时）、
  `api`（反射调用）、`note`（智能体通过 `POST /log` 写入的自定义标记）、`logs`（清空）。同步写入磁盘 `native_bridge.log`。
- **API 反射**：`GET /api` 从 `_G` 或点分路径（`World`、`Player`、`Actor`…）枚举成员 `{path, type}`（按字母排序），
  支持 `prefix` 前缀过滤（自动展开路径上的祖先表）、`depth` 0..3 展开子表（`lua_topointer` 防循环）、`limit` 1..1000；
  路径只允许 `[A-Za-z0-9_]` 点分标识符（非法返回 HTTP 400）。用于替代 7800 自省发现可调用接口。
- **并发**：Lua 任务串行在 UI 线程执行（队列 + 互斥），慢请求不阻塞其他连接的 `/health` 与日志查询。
- **HTTP 端点**（只监听 `127.0.0.1:7801`，除 `/health` 外均需 `X-MW-Token`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | `{ok, pid, port, lua_state, lua_calls, lua_errors, requests, hwnd, uptime_ms, log_seq, token_required, version, protocol, features{...}}` |
| GET | `/capabilities` | 自描述：`version/protocol/pid/port/features/limits/endpoints` |
| GET | `/modules` | 游戏进程已加载模块列表（注入诊断） |
| GET | `/rtti` | **RTTI 类索引（v2.5，L1 地基）**：无参返回摘要 `{ok, module, image_base, td/col/vtable/classes 计数, build_ms}`；`?name=X` 返回该类 `{name, qualified, vtables:[{rva,funcs}]}`。算法与版本无关（vtable[-1]->COL->TypeDescriptor 反查），旧版 V 类前缀自动剥离匹配；只读磁盘 mmap，不触游戏内存；feature 组 `rtti` 可经 /config 启停 |
| GET | `/objects` | **L1 对象层（v2.6）**：`?name=Class&read=64&max=20&scan_mb=4096` 堆扫描查找 RTTI 类的存活实例（qword == 运行时模块基址 + vtable RVA，VirtualQuery 枚举 + ReadProcessMemory 分块自防护读，纯只读崩溃安全）；返回 `{instances:[{addr,region_type,protect,hex}], instances_found, truncated, scan_capped, scanned_mb, elapsed_ms}`；feature 组 `objects` 可经 /config 启停 |
| GET | `/probe` | **任意只读内存读（v2.7）**：`?addr=0x1A2B3C&read=64` 经 ReadProcessMemory(self) 读任意地址（1~512B，坏页结构化 read_failed 不崩游戏）；返回 hex + qwords（前 8 个 qword 解码）+ module_rva（地址在游戏模块内时，可回溯离线类身份） |
| GET | `/callv` | **L1 直调（v2.7.1/2.7.2）**：推荐槽模式 `?obj=0x..&name=Class&slot=N[&arg1=&arg2=&arg3=]`——从 RTTI 类的运行时虚表内存解析函数地址并校验 obj->vtable 归属（not_instance 护栏）；原始模式 `?obj=&func=` 仅限交叉验证；返回 rax + elapsed_us（实测 0.2~0.5μs） |
| GET | `/config` | **运行时功能开关表（v2.4）**：`{ok, version, features:{lua,batch,wait,watch,stream,logs,api,modules,session,config}, persist_file, always_on}` |
| GET | `/logs?since=&limit=&level=&event=` | 日志环游标分页；`level` 为最低级别过滤（debug<info<warn<error），`event` 精确匹配；返回 `{ok, next, oldest, count, truncated, logs}` |
| GET | `/api?path=&prefix=&depth=&limit=` | Lua API 反射 |
| POST | `/lua` | `{"code","session"?,"timeout_ms"?}` → `{ok, count, results, via}` |
| POST | `/batch` | `{"items":[str|{code,label,session,timeout_ms}...max 32],"session"?,"timeout_ms"?}` |
| POST | `/session/reset` | `{"session":"name"}` 或 `{"all":true}` |
| POST | `/log` | `{"level","event","msg","detail"}` 写智能体日志 |
| POST | `/logs/clear` | 清空日志环（`log_seq` 归 1） |
| POST | `/config` | **启停端点功能组（v2.4）**：`{"features":{"lua":false}, "persist"?}`；未知功能名忽略；被禁用端点返回 403 `{ok:false, error:"feature_disabled", feature, hint}`，`/health /state /capabilities` 常开；persist=true（默认）写侧车 `native_bridge_features.json`，DLL/游戏重启后自动恢复 |
| GET | `/stream?since=&wait_ms=&limit=&types=&level=` | **长轮询事件流**：返回 `seq>since` 的事件；`wait_ms`（≤30000）内阻塞直到出现匹配事件（条件变量唤醒）或超时；`types` 逗号分隔精确过滤事件类型（如 `state,note`）、`level` 最低级别；返回 `{ok,next,oldest,count,truncated,more,waited_ms,events}` |
| GET | `/watch` | 列出状态探针与当前快照：`{ok,count,watches:[{name,builtin,interval_ms,timeout_ms,samples,changes,last_ts,last_change_ts,last_seq,ok,error?,data}]}` |
| POST | `/watch` | 注册/替换探针：`{name,code,interval_ms(50..60000),timeout_ms(50..5000)}`；name 匹配 `[A-Za-z0-9_-]{1,24}`、code≤64KB、最多 32 个；返回 `{ok,name,interval_ms,timeout_ms,replaced}` |
| POST | `/unwatch` | 删除探针：`{name}` 或 `{all:true}`；返回 `{ok,removed}` |
| POST | `/wait` | **条件等待**：`{code,timeout_ms(100..60000),interval_ms(20..5000),session?}` 循环在 UI 线程执行 Lua 直到首返回值 truthy；满足返回原 `/lua` 结果 + `satisfied:true,waited_ms,attempts`；超时返回 `{ok:true,satisfied:false,timeout:true,waited_ms,attempts,last}`；条件报错直接返回该错误 |

- **注入自检**：`/modules` 显示游戏进程加载的全部模块；手动映射的 DLL 不会出现在该列表，属预期。
- **状态流（v2.1，不是一次性静态查询）**：
  - **内置 `game` 探针**（`builtin=true`，500ms）：每次采样 `{lobby, edit, editing, running, cur_world, world, player, loading}`（来自 `IsMiniLobbyShown()` / `IsUGCEditMode()` / `IsUGCEditing()` / `IsUGCRunning()` / `WorldArchiveMgr:getCurWorldId()` / `type(World)` / `type(Player)` / `ClientGameMgr:getLoadingGame()`，全部 `pcall` 包裹）；采样值变化时写入 `state` 事件（`msg="watch 'game' changed"`，`data` = 变化后的快照 JSON），并唤醒所有在 `/stream` 上等待的客户端。
  - **自定义探针**：`POST /watch` 注册任意 Lua 代码（如 `return {x=..., y=..., z=...}`），后台 `state_watch_thread` 按 `interval_ms` 到期串行执行（UI 线程、独立会话 `__watch`、超时 `timeout_ms`）；首返回值（自动拆掉 `{ok,count,results}` 外壳，`data` 即返回值本身）与上次快照比较，仅变化时发 `state` 事件；`/watch` 列表返回 `data/samples/changes/last_seq`；探针报错时 `ok=false, error=...` 并发 `warn` 级 `state` 事件。
  - **长轮询 `/stream`**：日志环与探针事件共用同一条 `seq` 游标；`since` 之后没有匹配事件时在条件变量上等待，事件写入即 `notify_all` 唤醒（实测异步事件 0.6s 产生、`waited_ms≈600` 即返回）；`more=true` 表示本页被 `limit` 截断、`next` 指向最后一条已返回事件；`since` 早于 `oldest` 时 `truncated=true`。
  - **条件等待 `/wait`**：每次尝试是一段带指令预算的 Lua 执行，两次尝试间 `Sleep(interval_ms)`，期间其他 `/lua`、`/health` 请求照常处理（实测等待中被另一连接置位的 `_G` 标记唤醒、会话变量 `counter` 跨尝试递减生效）。
  - **可观测性**：注册/删除探针写 `watch` 事件，`/wait` 成功/报错写 `wait` 事件（含 `elapsed_ms`），`mw_native_logs` 与 `mw_native_stream` 可回放整条状态时间线。
- **协议兼容**：`version="2.5"`，`protocol=2`；`features` 可逐项探测（`sessions/batch/api_reflect/logs/lua_timeout/stream/watch/wait/config`，其中 `features.runtime` 为运行时功能开关表），`limits` 增加 `watches:32, watch_interval_ms_min:50, watch_timeout_ms_max:5000, stream_wait_ms_max:30000, wait_timeout_ms_max:60000`；客户端对旧版 DLL 会降级（缺日志/反射/状态流能力时相应工具返回结构化错误，不影响 `/lua`）。

---

## 3.5 无需 UI 直接打开本地地图（真机验证，v2.1）

游戏 C++ 托管的 Lua 对象 `WorldArchiveMgr` 全局可见（类表在 `debug.getregistry().WorldArchiveMgr`）：

- `WorldArchiveMgr:getMyWorldList()` → worldlist（`wl:getNumWorld()`、`wl:getWorldDesc(i)` 返回 worlddesc：`worldid` / `worldname` / `owneruin` / `realowneruin` / `worldtype` / `gameLabel` / `fromowid`，另有 `wl:getWorldGameLabel(i)`）；
- `WorldArchiveMgr:getCurWorldId()` → 当前世界 id（大厅为 0）；
- `WorldArchiveMgr:requestEnterWorld(worldid)` → 请求进入地图（替代 `MainMenuStage_Enter` / `MyModsEditorFrameStartGameBtn_OnClick` 等界面路径）。

实测：在大厅（`IsMiniLobbyShown()=true`、`curWorldId=0`）调用 `requestEnterWorld(31024076992189)` 返回 `true`，约 2.4s 后 `IsUGCEditMode()=true`、`getCurWorldId()==31024076992189`、`IsMiniLobbyShown()=false`，**全程零鼠标/键盘事件**（本机 28 张本地地图均可枚举）。

MCP 封装：

- `mw_local_maps(name_contains="")` → 原生桥 stdlib op `list_maps`：`{ok, count, total, cur_world, maps:[{index, worldid, name, worldtype, gameLabel, owneruin, ...}]}`；
- `mw_open_map(worldid | index | name_contains, confirm=true, wait_enter=true, timeout_ms=10000)`：
  1. 先 `list_maps` 定位目标（`worldid` 直接匹配；`index` 取列表下标；`name_contains` 需唯一匹配，多匹配返回候选列表让调用方改用 worldid；本地列表里没有的 worldid 也允许直接尝试）；
  2. stdlib op `enter_map`（`confirm=true` 才执行）：`WorldArchiveMgr:requestEnterWorld(worldid)`，返回 `accepted / method / cur_world_before`；
  3. `wait_enter=true` 时用 `/wait` 轮询 `cur_world == worldid 且 (IsUGCEditMode() 或 IsUGCEditing() 或 IsUGCRunning())`（注意 `getCurWorldId()` 可能在地图下载/加载阶段就变为目标 id，所以必须同时要求真正进入编辑/运行态），返回 `entered / waited_ms / attempts`；超时则 `ok=true, entered=false, timeout=true, wait_detail=...`，提示用 `mw_game_state` / `mw_native_wait` 继续确认而不是重复调用。
- `mw_game_state()` → 读内置 `game` 探针缓存（`data` = `{lobby, edit, editing, running, cur_world, world, player, loading}` + `samples / changes / last_seq`），探针不可用时回退一次性 stdlib op `game_state`。


> 前置条件：需已在游戏大厅（`IsMiniLobbyShown()=true`，本机地图列表已加载）中；在登录/标题页（`IsShowHomePage()=true` 且 `getMyWorldList():getNumWorld()==0`）时 `requestEnterWorld` 会返回 `false`（此时 `mw_local_maps` 为空、`mw_open_map` 返回 `requestEnterWorld returned false`，属预期）。地图下载/加载期间 `cur_world` 可能先变化而 `IsUGCEditMode()` 仍为 false，`mw_open_map(wait_enter=true)` 会等到真正进入编辑/运行态或超时。

> 注意：进入地图会离开当前世界，`mw_open_map` 标注为 destructive，必须 `confirm=true`；`enter_map` 在 Lua 侧也再次校验 `confirm`。

---

## 3.6 智能体方块读写闭环（官方 UGC Block 服务，真机验证）

官方坐标体系：方块坐标是整数格 `(x, y, z)`，`x` 东(+)/西(-)，`y` 上(+)，`z` 南(+)/北(-)；`face` 为 FaceDir（`0` 西 `1` 东 `2` 南 `3` 北 `4` 下 `5` 上）；`color` 为 `0xRRGGBB` 整数（默认 `-1`），仅对颜色方块（`blockid=605`）生效。

关键真机结论：编辑态主 Lua 状态 `_G` 里没有全局 `Block`（那是沙盒脚本环境的全局），`World` 也只是未绑定实例的 tolua 类表（`GetBlockId` 等全部返回 0 个值）。官方方块服务在引擎态的真实入口是 `package.loaded["luascript.ugc.framework.services.Block"]`（实例方法，冒号调用）：`PlaceBlock(blockid, x, y, z, face, color[, worldId, trigger])`、`ReplaceBlock(...)`、`DestroyBlock(x, y, z, dropitem[, worldId, trigger])`、`GetBlockID / GetBlockDir / GetBlockData`、`IsAirBlock / IsSolidBlock / ...`。`native_stdlib.lua` 的 `block_service()` 优先取该模块，找不到时才退化到全局 `Block`。

颜色方块会被引擎量化成预染色方块 id：`605 + 0xFF0000 → 610`、黑→602、白→600、黄→613、青→612、橙/灰→607…（`GetBlockDir/GetBlockData` 返回其变体/朝向，不是 RGB）。因此带色写入的校验规则是「该格非空且与写入前不同」，计入 `recolored`，实际 id 用 `mw_block_get` 读回。

MCP 工具（均不再回退文件桥：UGC3.0 沙盒无文件 IO、实测离线；桥不在线返回 `NATIVE_BRIDGE_UNAVAILABLE`）：

- `mw_block_place_blocks(blocks | box, blockid=605, color=None, face=0, mode="place"|"replace", verify=True, batch_per_tick=150)`：分块调用 stdlib `place_batch`；`mode="replace"` 走 `ReplaceBlock`；`verify` 时逐格 `GetBlockID` 回读，返回 `{ok, total, done, failed, verified, mismatch, recolored, mismatches?, first_error}`，`ok = failed==0 && mismatch==0`。
- `mw_block_get(x, y, z)`：stdlib `block_get` → `{ok, x, y, z, blockid(0=空气), dir?, data?}`（只读）。
- `mw_block_remove_blocks(blocks | box, drop=False, verify=True, confirm=False)`：stdlib `block_remove`，内部走 `DestroyBlock`，`verify` 时回读应为 0（空气）；无 `confirm=true` 直接返回 `CONFIRM_REQUIRED`（destructive 工具）。

真机实测（2026-12-31，地图 `31024076992189` 编辑态）：放置 3 格 605 → `done=3, verified=3, mismatch=0`，读回 `[605, 605, 605]`；`mode="replace"` 改 1 格为基岩 → 读回 `1`；带色 2×2（`color=0xFF0000`）→ `done=4, verified=4, recolored=4`，读回 `blockid=610, dir=2, data=2`；删除无 confirm → `CONFIRM_REQUIRED`，带 confirm → `done=3, verified=3`，读回 `[0, 0, 0]`；删除带色 2×2 → 读回 `0`。

---

## 3.7 v2.2：超时护栏与 capture 事件修复（真机 + 宿主验证）

- **问题 1（超时护栏绕过）**：v2.1 仅在主状态无调试 hook 时安装 `lua_sethook`；游戏已有 hook 时整段墙钟保护被跳过，`while true do end` 可永久占用 UI 线程。v2.2 改为「保存 + 合并 mask + 转发 + 恢复」链式 hook，既不覆盖游戏自身 hook，也保证每次 `/lua` 都有墙钟兜底。
- **问题 3（capture 事件刷屏）**：游戏在多个 `lua_State` 间频繁切换并反复调用 `lua_gettop`，v2.1 每次切换都 `g_capture_count++` 并写 `capture` 事件（实测 155k 条 / 25MB）。v2.2 只对最多 8 个不同状态指针去重计数，事件节流为 ≤1 条/秒；`g_L` 仍随活跃状态更新以保证 `/lua` 命中正确状态。
- **验证（独立 Lua 宿主，链接真实 `lua51.dll`）**：宿主预置 `debug.sethook(function() GAME_HOOK_TICKS=... end, '', 10000)` 后注入 v2.2：
  1. `/health` v2.2、`lua_state=true`；预置 hook 可见；
  2. `while true do end` + `timeout_ms=300` → 0.35s 返回 `stage:"timeout"`（v2.1 在同样条件下会永久挂起）；
  3. 超时期间游戏 hook 被转发 8000+ 次，执行后 `debug.gethook()` 仍存在（hook 已恢复）；
  4. 双状态高频切换下 `event=capture` 仅 1 条、`captures` 稳定在 1..8。
- **真机验证（PID 9752，地图 31024076992189 编辑态）**：`while true do end` + `timeout_ms=300` → 0.31s 返回 `stage:"timeout"`，游戏存活；5 秒内 `log_seq` 增长 **0**（v2.1 约 19 条/秒）；`capture` 事件仅 4 条（对应 4 个不同 `lua_State`）；方块读写闭环与 `mw_ping` 复测全通过。

---

## 3.8 v2.3：JSON/路径健壮性与可移植性（宿主 + 真机验证）

- **配置 JSON 字符串转义**：`read_config` 原先用手写子串查找提取 `token` / `log`，把 JSON 里的 `\\` 当成两个普通反斜杠读入，导致 Windows 路径含双反斜杠而 `fopen` 失败。v2.3 新增 `json_string_field()` 正确还原 `\\`、`\"`、`\/`、`\n`、`\r`、`\t`、`\b`、`\f`。
- **CJK / 非 ANSI 路径**：新增 `open_file_any()`，先用 `CP_UTF8` `MultiByteToWideChar` + `_wfopen` 打开（失败再退 `CP_ACP` 与 ANSI `fopen`），配置 JSON 与日志文件均改走该函数；日志句柄按路径缓存并加互斥锁，每行 `fflush`。
- **验证（独立 Lua 宿主链接真实 `lua51.dll`，注入 v2.3 共 12 项断言全部 PASS）**：
  - 配置路径位于 `中文目录 空格\native_bridge.json`（UTF-8 中文 + 空格），`log` 字段为含反斜杠的中文路径 `原生桥日志.log`：DLL 成功读取端口 7805 与 token，并准确把日志写到预期中文文件（根目录无残留双反斜杠乱码文件）；
  - 宿主预置 `debug.sethook`：`while true do end`（300ms 超时）0.32s 返回 `stage:"timeout"`，游戏 hook 在超时期间转发 8000+ 次且执行后仍保持安装；协程 `coroutine.wrap(while true do end)()` 0.35s 内同样被超时护栏终止；
  - `return math.huge, -math.huge, 0/0, 1/3` 返回合法 JSON `["inf","-inf",null,0.3333333333333333]`；capture 事件有界（≤4）；stdlib 1.4.1 在会话内正常加载执行。
- **助手与客户端跨权限/跨运行目录适配**：
  - `_pid_alive`（助手与客户端两侧）在 `OpenProcess` 失败且错误码为 `5`（`ERROR_ACCESS_DENIED`）时返回 True，避免非提权客户端把提权助手或 High IL 游戏误判为死进程；输入小助手 `pywin32` 侧同样处理 `winerror==5`。
  - 助手 `_Server` 改为 `ThreadingMixIn`（`daemon_threads=True`），`inject`/`hijack`/`reload` 在 `op_lock` 内串行执行；`ping`/`status` 不被长注入阻塞。`spawn_replacement()` 给子进程环境补 `PYTHONPATH`（包父目录），且只认 `pid == proc.pid` 的新写入本地 info 文件（避免误匹配旧便携镜像里的其它 pid）。
  - 跨 `MW_RUNTIME_DIR` 便携镜像位于 `%LOCALAPPDATA%\MiniWorldMCP`：助手与客户端未显式设置 `MW_RUNTIME_DIR` 时会镜像/查找 `native_bridge.json`、`native_helper.json`；**显式设置 `MW_RUNTIME_DIR` 时完全隔离，不读也不写共享镜像**（测试/沙盒不会误连真机）。客户端 `_http` 对 `BRIDGE_UNREACHABLE` 与 `HTTP 401/403` 自动尝试下一候选配置并缓存可用 `(port, token)`。
  - 启动器生成（`launchers.py`）始终生成到 `<runtime>/tools/` 并配套 `<stem>.env.cmd`（含 `MW_RUNTIME_DIR`、`PYTHONPATH`、可选 `MW_GAME_INSTALL_DIR`），自提权 `.bat` 在 UAC 前后各 `call` 一次 env 文件，保留解释器路径（`Path(sys.executable).resolve()`）与隔离运行目录。
  - 打包：`setup.py` 自定义 `bdist_wheel.get_tag()` 返回 `("py3", "none", "win_amd64")`，保持平铺纯包布局（无 `.data/purelib` 嵌套），跨 Python 3 版本可用且不会被误装到非 Windows 平台。

---

## 3.9 stdlib 1.4.1：主 Lua 状态真实服务模型与原生 FGUI（真机回归通过）

旧文件桥脚本运行在沙盒脚本实例（`Block/Player/Actor/Chat` 为全局绑定，但无文件 IO）；原生桥执行在**引擎主 Lua 状态**，环境完全不同：

- **`_G` 服务全局为 nil**：`Block`、`Player`、`Actor`、`Chat`、`Item`、`Mod` 在主 `_G` 里都是 `nil`。stdlib 通过 `ugc_service(name)` 取 `package.loaded["luascript.ugc.framework.services." .. name]` 并**冒号调用**（`svc:Method(...)`）。
- **位置与宿主 UIN**：`Player` 服务有 `GetHostUin()`（真机返回 `1528213181`），**没有** `GetPosition`；坐标由 `Actor:GetPosition(uin)` 读取，其返回值为**多返回值数字 `(x, y, z)`**（实测 `0.5, 7, 0.5`），`pos_xyz` 同时兼容多返回值与 `{x,y,z}` table。传送用 `Actor:SetPosition` 依次尝试 `(id, x, y, z)` 与 `(id, {x,y,z})`。通知用 `Chat:SendSystemMsg`。
- **原生 FGUI（miniui）**：`_G.GRoot` 是 table，需 `GRoot.getInstance(GRoot)` 拿到 `miniui.GComponent` userdata（`normalizeRootObj` 对 table 先走 `getInstance`）；`numChildren` 是**方法**（`inst:numChildren()`），`getChildAt(i)` 是 **0 基索引**，`localToGlobal` 接收单个 `{x=0,y=0}` table，根尺寸由 `getWidth()/getHeight()` 读取（如 `1305×720`，非物理像素 1:1）。`ui_act` 优先调用根 `getInputProcessor()` 上的 `simulateClick(node)`，**绕过 Windows UIPI 且不移动鼠标**——真机已在登录页通过 `mw_fgui_find(name="btn_into_login")` + `mw_fgui_act` 点击「进入游戏」成功进入大厅。
  - 修复的历史 bug：`fguiRoots("groot")`（来自路径首段 `groot/...`）原先去查 `_G.groot`（nil）导致 `resolveUINode` 对所有路径引用报 `STALE_REF: root groot no longer available`，现已把 `groot` / `GRoot` / `root` 统一映射到全局 `GRoot`。
  - 真实 miniui userdata 的 `tostring` 为 `"userdata: 0x..."` 且元表 `__index` 为闭包隐藏类名，`nodeClass` 现按方法签名归类：`getFuiInput` → `miniui.GTextInput`；`getTitle` / `getTextField` → `miniui.GButton`；`numChildren`/`getChildAt` → `miniui.GComponent`；`getText` → `miniui.GText`。因此 `mw_fgui_find(cls="Button")` 在真机可正确返回按钮（`miniui.GButton`）。
  - `ui_coord_convert` 修复了 `local gw, gh = r0 and rootWH(r0) or nil, nil` 因 Lua `and/or` 截断多返回值导致 `gh=nil`、纵向换算失效的 bug。
  - `STALE_REF` 保护按路径重解析并核对节点名（改名或越界即拒绝点击）；敏感词（删除/购买/退出等）与危险方法名需 `confirm=true`。
- **模型/道具/预制体**：`set_model` 用 `Actor:ChangeCustomModel` 与 `GameObjectService:FindObject(id):GetComponent("Model")`；`spawn_prefab` / `item_*` 走对应 `Mod` / `Item` 服务模块。
- **方块与坐标边界事实**：`PlaceBlock`/`DestroyBlock` 在边界哨兵方块（如 `blockid=4095`，坐标 `(3000,120,3000)` 实测 `DestroyBlock` 返回 `true` 但方块立即恢复为 4095）上返回成功并不代表格子已改变，因此 `block_apply` 以 `GetBlockID` 回读为准（`verified/mismatch/recolored`）。在普通可建造区域（如 `(8,62,8)`）实测放置/替换/删除与 `axis_marker` 放置清除均 100% 回读通过。
- **工具面收敛**：`server.py` 移除 `_bridge` / `_call_bridge` / `_native_or_bridge` 与 6 个文件桥工具，总工具数 **75**；`_native_op` 统一处理纯原生 op（离线返回 `NATIVE_BRIDGE_UNAVAILABLE`），`mw_ping`/`mw_probe_*`/`mw_model_set`/`mw_model_attach` 的 `timeout_ms` 参数透传与 `mw_lua_run` 的 `try_lua(timeout_ms=...)` 透传均已修正。删除模块/文件：`minworld_mcp/bridge.py`、`script_bootstrap.py`、`resources/bridge.lua`、`resources/script_bootstrap.default.json` 及 `official_mcp.inject_bridge_script`。`fgui_client`/`importer` 改用 `NativeBridgeAdapter`。
- **真机回归环境**：游戏进程 PID **2912**（v2.3，`lua_state=true`），地图 `31024076992189` 编辑态；验证覆盖 `mw_ping`、`mw_player_get_pos`、`mw_lua_exec`/`mw_lua_run`、`mw_block_place_blocks`（普通与带色 610 量化）/`mw_block_get`/`mw_block_remove_blocks`、`mw_job_status`、`mw_fgui_probe`/`mw_fgui_snapshot`/`mw_fgui_find(cls="Button")`/`mw_fgui_hit`/`mw_fgui_act`（登录点击 + 无效 ref 安全 STALE_REF）、`mw_ui_coord_convert`、`mw_world_coords`、`mw_axis_marker` 放置与清除（verified=7/7）、`mw_official_tool` 调用 `ResourceAssetTools.list_map_resources`（`.run` 表调用）及白名单拒绝、`mw_ui_shot` 带标注截图；所有测试方块均已清理并读回 0。

---

## 4. 安全边界

- **助手**：`127.0.0.1` 随机端口 + 每次启动随机 192-bit Token（`runtime/native_helper.json` 限当前用户 ACL）；
  操作白名单 `ping / status / inject / shutdown / modules / reload / probe / hijack`；不接受任意命令。
- **DLL 白名单**：`inject` 只允许固定的随包路径 `minworld_mcp/native/mw_bridge.dll`（SHA-256 随结果返回）；目标进程名必须精确等于 `MiniGameApp.exe`。
- **自更新**：`reload` 由提权父进程以 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` 直接派生新助手（继承管理员令牌，无需再 UAC）。
- **原生桥端口**：只绑回环、必须 Token；先鉴权再读请求体（401 不读取 body），`Content-Length` > 4 MiB 直接 413，并发连接上限 64（超出 503），每连接收/发超时 15s；DLL 不做文件/网络外连，不读写磁盘（除配置/日志路径外）。
- **线程安全**：Lua 只在游戏 UI 线程执行（`WndProc` 子类 + 任务队列 + `WM_APP`）；任务泵用 `compare_exchange` 防重入/并发竞态，`g_hwnd` 为原子变量；若找不到主窗口则返回 `stage:"nowindow"`，绝不从工作线程直接调用 Lua（LuaJIT 状态非线程安全）。
- **UAC 流程**：用户双击 `tools/start_native_bridge_admin.bat`（按 `%~dp0` 定位，可随仓库放到任意路径/盘符）→ 同意 UAC；之后本会话内无需再操作。pip 安装场景由 `launchers.ensure_launcher_bat("native_helper")` 生成到 `<runtime>/tools/start_native_bridge_admin.bat`（与仓库内文件名一致）。
- **自动注入**：提权助手在线期间，MCP 会自行完成注入——启动时后台监视（默认每 8s，`MW_AUTO_INJECT=0` 关闭、`MW_AUTO_INJECT_INTERVAL` 调整）发现桥不可达立即 `inject`；`mw_lua_run` / `mw_native_lua|session|batch|api` / 各玩法工具执行前也会尝试一次；游戏重启后自动重新注入。失败节流（注入失败 20s 冷却、助手离线 45s 退避），不会拖慢热路径；`mw_native_status().auto` 暴露 {enabled, watcher, last_ok, last_reason, last_error, attempts, injected}。自动路径绝不使用 7800 兜底（EV-CLEAN-2027-01-02：死参数 `trigger_state`/假字段 `triggered_state_probe` 已从 ensure_injected/auto_inject 移除，改以 `ready`=lua_state 已捕获 显式区分注入成功与业务就绪）。唯一必须由人完成的是同意 UAC 启动助手（OS 权限限制）。

---

## 5. 使用流程

1. 启动游戏（开发者/编辑模式，打开地图进入编辑态）。**7800 不再是前置条件**（若只做编辑器数据模型操作才需要它）。
2. 双击 `tools/start_native_bridge_admin.bat`（或 `mw_native_status()` 错误提示中给出的生成路径），UAC 点“是”（每会话仅此一次；`mw_native_status().helper.running == true`）。
3. **注入会自动发生，无需手动调用**：MCP server 启动时即运行后台监视线程（默认每 8s；`MW_AUTO_INJECT=0` 关闭、`MW_AUTO_INJECT_INTERVAL` 调间隔），发现 7801 不可达且助手在线就自动执行注入；`mw_lua_run` / `mw_native_lua|session|batch|api` 以及 `mw_ping` / `mw_player_*` / `mw_block_place_blocks` / `mw_block_get` / `mw_block_remove_blocks` / `mw_model_*` / `mw_item_*` / `mw_notify` 等工具在执行前也会先尝试自动注入。**游戏重启后会自动重新注入**，无需任何手动步骤；失败按 20s 冷却 / 助手离线 45s 退避节流，可用 `mw_native_status().auto` 查看自动注入状态。`mw_native_inject` 仅在需要立即强制重注入/指定 pid 时使用。
   DLL 注入后由自身 IAT hook 后台自动捕获 `lua_State*`（不依赖 7800）。
4. `mw_native_status()` → `bridge.lua_state == true` 即就绪（`auto.watcher` 显示后台监视是否已启用）：
   - `mw_native_lua("return World ~= nil", confirm=True)`
   - `mw_lua_run(code, confirm=True)` 自动走原生桥同步读回；桥不在线时回退 7800 提交式。
5. 之后全部动作可只依赖原生桥（127.0.0.1:7801）：
   - 玩法动作（不再回退文件桥，离线统一返回 `NATIVE_BRIDGE_UNAVAILABLE`）：`mw_player_get_pos` / `mw_player_teleport` / `mw_block_place_blocks` / `mw_block_get` / `mw_block_remove_blocks` / `mw_job_status` / `mw_spawn_prefab` / `mw_model_*` / `mw_item_*` / `mw_notify` / `mw_probe_*`（原生桥在线即走 `native_ops`）；
   - 探索接口：`mw_native_api(path="World", prefix="World.", depth=1)`；
   - 分步调试：`mw_native_session(code, confirm=True)`（REPL 持久变量、`reset=True` 重置）；
   - 批量往返：`mw_native_batch(codes=[...], confirm=True)`（≤32 段，一次往返）；
   - 可观测性：`mw_native_logs(since=next)`（游戏侧操作时间线）、`mw_native_log_event("开始放置")`（写标记）、`mw_mcp_audit_log(only_failed=True)`（MCP 工具调用审计）。
   - 状态流：`mw_game_state()`（当前快照）→ `mw_native_stream(since=next, wait_ms=20000, types='state')`（阻塞等待下一次状态变化）→ `mw_native_watch(action='add', name='pos', code='return {x=...}', confirm=True)`（自定义探针）→ `mw_native_wait('return IsUGCEditMode() and true or false', timeout_ms=8000, confirm=True)`（条件等待）。
   - 打开地图：`mw_local_maps()` → `mw_open_map(worldid=..., confirm=True)`。
   - 能力探测：`mw_native_capabilities()`。

**实测样例**

```json
// mw_native_inject 结果（节选）
{"method": "ManualMap", "base": "0x7f0000", "relocated": true, "via": "thread_hijack",
 "tid": 32252, "orig_rip": "0x7ffcf04b79ac", "tls_callbacks": 1, "imports": 152, "config_via_export": true,
 "bridge_reachable": true, "loaded": true}

// mw_lua_run("return 1+1, 'hello', {a=2}", confirm=True)
{"ok": true, "count": 3, "results": [2, "hello", {"a": 2}], "via": "native_bridge", "success": true}

// 数组化返回：mw_native_lua("return {10,20,30}", confirm=True)
{"ok": true, "count": 1, "results": [[10, 20, 30]], "via": "native_bridge"}

// mw_native_api(path="_G", depth=0)
{"ok": true, "path": "_G", "count": 39, "items": [{"path": "print", "type": "function"}, {"path": "string", "type": "table"}, ...]}

// mw_native_logs(since=0, event="lua", limit=2)
{"ok": true, "next": 14, "oldest": 1, "count": 2, "truncated": false,
 "logs": [{"seq": 13, "ts": 1798712398766, "level": "info", "event": "lua", "msg": "ok count=1", "detail": "code_digest=...", "elapsed_ms": 0.4}, ...]}

// mw_native_session("x = 41; function bump() return x + 1 end", confirm=True) → 下一次 "return bump(), x"
{"ok": true, "count": 2, "results": [42, 41], "session": "repl", "via": "native_bridge", "success": true}
```

> 端到端验证：在链接真实 `lua51.dll` 的测试宿主中已验证日志环游标/过滤、会话持久与隔离、批处理、API 反射（含前缀/深度/非法路径 400）、
> 超时保护（`while true do end` 0.6s 内返回 `stage:"timeout"` 且桥仍存活）、慢 Lua 期间 `/health` 2ms 响应、鉴权 401、`native_ops` 全链路（含会话丢失自动重部署）。
> v2.1 状态流 25 项新断言全部通过：内置 `game` 探针采样与变化事件（`data` 为解包后的状态表）、`POST /watch` 自定义探针、`/stream` 长轮询被异步 `note` 事件唤醒（`waited_ms≈600`）、游标/类型过滤/等待超时、`/unwatch`、`/wait` 立即满足/超时/报错透传/异步条件满足/会话变量跨尝试持久、`logs` 中 `state`/`watch`/`wait` 事件；真机上 `WorldArchiveMgr:requestEnterWorld` 无 UI 进入地图已验证（见 §3.5）。

---

## 6. 诊断操作（仅助手内部）

| 操作 | 用途 |
|---|---|
| `modules` | 列出游戏已加载模块（名称/基址/大小），确认 `lua51.dll`、`ace-base64.dll`、`ucrtbase.dll` 等 |
| `probe` | 远程线程探针：在目标进程写标记 stub 并 `CreateRemoteThread`，确认是否被执行（ACE 下结果为 `0xDEADC0DE` + 标记未写） |
| `hijack` | 线程劫持探针：挂起 UI 线程 → 改 RIP 写标记 → 跳回（寄存器保存/恢复），确认 `SetThreadContext` 可用 |
| `reload` | 助手从磁盘源码热重载（子进程继承管理员令牌，无需 UAC） |

## 3.10 v2.4：运行时功能开关（/config）与高信息密度返回（独立宿主 21 项验证通过）

### 运行时功能开关

- **开关表**：`lua / batch / wait / watch / stream / logs / api / modules / session / config` 十个功能组，运行时经 `GET /config` 读取、`POST /config {"features":{...},"persist":true}` 修改，立即生效且互不影响（关 `lua` 不影响 `batch` 与诊断端点）。
- **路由守卫**：`handle_client` 在鉴权后按路径映射功能组，禁用时返回 HTTP 403 `{"ok":false,"error":"feature_disabled","feature":"<name>","hint":"POST /config ...","version":"2.5"}`；`/health`、`/state`、`/capabilities` 为诊断端点永远可用。
- **持久化**：开关写入主配置同目录的侧车文件 `native_bridge_features.json`（`open_file_any` 按 UTF-8→宽字符打开，支持中文目录）；DLL 初始化时 `read_config` 读取侧车恢复开关，游戏重启/重新注入后保持。`/config` 响应中的 `persist_file` 路径经 `path_json_utf8`（CP_UTF8 严格校验 → CP_ACP 回退）转成合法 UTF-8 JSON 字符串（注入器传入 UTF-8 路径与 Win32 发现的 ANSI/GBK 路径均正确）。
- **已知坑（已在 v2.4 修复）**：`features_json_locked` 最初用 `out = "{"` 覆盖而非追加，导致 capabilities 的 `features.runtime` 与侧车文件丢失前缀；`parse_error_line` 需同时兼容 Lua 5.1 完整块名 `[string "=mw_bridge"]:N:` 与 LuaJIT 短格式 `mw_bridge:N:`（注意超时消息 `mw_bridge: lua execution timeout` 中 `:` 后非数字，解析安全返回 0）。

### 高信息密度返回

- `/lua` 响应统一追加 `elapsed_ms`；`detail:"full"` 额外返回 `timeout_ms`、`hook`（链式超时护栏是否武装）、`lua_mem_kb`（执行后 `collectgarbage("count")`，失败为 -1）、`session` 与错误 `error_line`（从错误消息解析行号）。
- `/batch` 每项已有 `elapsed_ms`，v2.4 追加顶层 `ok_count`、`error_count`、整批 `elapsed_ms`。
- MCP 层：`mw_lua_run` / `mw_lua_exec` 新增 `detail` 参数（默认 compact，`full` 透传桥）；`mw_native_config` 工具封装 `/config` 读写（离线返回结构化 `NO_BRIDGE_CONFIG`/`NATIVE_BRIDGE_UNAVAILABLE`，未知功能名客户端即拒 `BAD_REQUEST`）；`MW_7800_FALLBACK=0` 可禁用 `mw_lua_run` 的 7800 回退，强化 7801 单通道部署。

### 独立宿主验证（链接真实 lua51.dll，21/21 PASS）

默认开关表全开、中文目录 `persist_file` 返回合法 UTF-8、compact 与 full 两种密度、`error_line=2`、POST 禁用 lua 后 `/lua` 403 且 `/health` `/state` `/batch` 正常、重新启用、侧车写入与内容正确、**宿主进程重启后开关从侧车恢复**（watch=false 保持）、重新启用恢复、capabilities 携带 `features.runtime` 与 `/config` 端点声明。

## 3.11 v2.5：RTTI 透视层（/rtti，L1 vtable 直调的地基）

### 设计与算法

- **算法与 `tools/sdk_verify.py` 完全同源**（移植自 DumpSDK `SRC/main.cpp`）：解析 PE32+ 段表 → 在非执行段扫描 TypeDescriptor（`.?A` 前缀、TD+8 spare==0、8 对齐）→ 在 `.rdata` 扫描 COL（`sig=1`、`pSelf==self` 的 24 字节结构，x64 指针字段为 32 位 RVA）→ 扫描 `.rdata` qword 反查 `vtable[-1]` → 枚举虚表槽数（函数指针必须落在执行段）。
- **与游戏版本无关**：全部结构从模块文件自身重新推导，不依赖任何硬编码 RVA——游戏更新重排段/改名类后依旧可用。类名匹配键自动剥离旧版混淆的 V 前缀（`VScriptBridge` → `ScriptBridge`）。
- **只读安全**：DLL 从磁盘 memory-map（`CreateFileMappingA`），不触碰游戏内存，不调任何引擎函数；默认定位 `libSandboxGame.dll`（可 `?module=` 指定）。首次调用全量索引约 **140ms**（73.5MB DLL、5016 个带虚表的类），结果缓存，之后查询零开销。
- **端点**：`GET /rtti` 摘要；`GET /rtti?name=ScriptBridge` 类详情；feature 组 `rtti` 可经 `/config` 启停；capabilities 端点清单已声明。

### 交叉验证（C++ CLI vs sdk_verify.py，同一 2026-12-31 版 libSandboxGame.dll）

`mw_bridge_cli.exe`（同一源码 `-DMW_STANDALONE_CLI` 编译，离线运行）与 Python 版结果逐项一致：`ScriptBridge` 25 槽、`ScriptBridgeBlock` 25、`CallLuaFunctionCommand`/`LoadLuaCommand` 1、`MainWorldProxy` 27、`GameMode` 133、`BlockBaseTable` 130/132（多继承双虚表）。

### MCP 与后续

- MCP 工具 `mw_native_rtti`（工具总数 76→77），离线返回结构化 `NO_BRIDGE_CONFIG`；伪桥单测覆盖摘要/类详情/未知类/feature 守卫。
- L1 后续路线：经 `/rtti` 确认桥接类结构 → 逐槽恢复函数语义（真机探针）→ mw_bridge 挂接引擎直调（仅限只读查询先行，全部挂在功能开关与版本指纹守卫之后）。**真机生效条件**：游戏重启后自动注入 v2.5 DLL。

## 3.12 v2.6：L1 对象层（/objects，堆扫描实例发现）

### 设计

RTTI 层（§3.11）解决了「类 → vtable RVA」；对象层解决「这个类有哪些存活实例」：

- 构造出的 C++ 对象在偏移 0 存 vtable 指针，因此按 **qword == 运行时模块基址 + vtable RVA**
  匹配即可定位实例（运行时基址由 `GetModuleHandle("libSandboxGame.dll")` 现算，兼容 ASLR）；
- `VirtualQuery` 枚举全部已提交可读区域（RW/R/XR/XRW/WC/XWC，跳过 PAGE_GUARD），
  8 字节对齐 qword 扫描，支持一类多 vtable（上限 8 个目标值）；
- **纯只读 + 崩溃安全**：所有内存访问（区域扫描与对象头 hex 预览）均走
  `ReadProcessMemory(GetCurrentProcess(), ...)`——坏页/已释放页只让拷贝失败返回 0，不会 AV 崩游戏；
  **不用 SEH**：实测编译参数从 `-fno-exceptions` 改为 `-fms-exceptions`（clang 支持 `__try` 的前提）
  会破坏 Lua 编组（UI 线程停止处理 WM_APP，`/lua` 全部超时；v2.5 同代码原参数立即恢复正常，
  A/B 定位于编译参数），已回退原参数并改用 RPM 自防护读；
- 参数：`read`（hex 预览字节数，默认 64 上限 512）、`max`（实例数上限，默认 20 上限 200）、
  `scan_mb`（扫描量上限，默认 4096MB）；返回 `scan_capped/truncated/scanned_mb/elapsed_ms`；
- **v2.6.1 自匹配伪影修复**：进程内自扫时请求线程栈上的 `targets[]`（栈区也是 RW 提交内存）
  与 4MB `chunk` 缓冲（持有被扫内存的拷贝）都会自匹配，产生随请求漂移的假实例
  （真机症状：三个类扫描命中同一地址、同地址跨类呈现不同 vtable 值）；
  修复为排除请求线程栈区与 chunk 缓冲地址范围后，伪影归零、双 pass 完全稳定；
- feature 组 `objects` 可经 `/config` 启停；扫描全程持锁范围最小化（RTTI 索引解析后即释放锁再扫描）。

### 槽语义静态分析同步产出（tools/vtable_disasm.py，ScriptBridge 家族）

新增 `tools/vtable_disasm.py`（复用 sdk_verify.py 的 Pe 解析 + capstone 反汇编，纯读盘），
对 `ScriptBridge`（vtable RVA 0x39A42C8）与 `ScriptBridgeBlock`（0x39A47D8）完成 25 槽语义恢复：

- **槽 1–20**：Rainbow::Object 基类样板（`jmp [rip+X]` 链式 thunk，两类完全相同）；
- **槽 23**（共享）：消息校验 `f(this, int id) -> bool`：`id > 0x27` 直接 true，≤0x27 走 `this+0x28` 数组深查 → **40 个内建消息槽**；
- **槽 21**（共享）：按 id 索引 `this+0x28` 数组（元素 0x168 字节）分发；
- **槽 24**：`ScriptBridge` 转发到内嵌对象 `+0x18` 的 vtable+0x590（槽 178）；`ScriptBridgeBlock` 是纯 getter：`return (int)inner->0x38`；
- **槽 22**：事件调用入口 `char f(this, void* param)`，默认消息 id 0x2719(10009)，以 `[this+0x160]` 作 uid；
- **ScriptBridgeBlock 已确认字段**：`+0x160` = uid int（-1 无效）、`+0x30` = 内嵌对象指针（其 +0x38 = int id）。

### MCP 与真机

- MCP 工具 `mw_native_objects`（工具总数 77→78，v0.8.0 / DLL v2.6）；
- 验证路径：`/objects?name=ScriptBridgeBlock` 找到实例 → 读 +0x160/+0x30 字段 → 与 Lua 侧状态对照。

### 真机实测结论（2027-01-01，v2.6.1，地图 31024076992189 编辑态）

- **vtable 算术交叉验证**：ScriptBridge/ScriptBridgeBlock 运行时 vtable 指针之差
  精确等于静态 RVA 差 0x510，推得运行时模块基址 0x7FFCDB4D0000 —— RTTI→运行时地址链路闭环。
- **真实例（修复后稳定）**：ScriptBridge @ 0x137CE09D0（+0x10 内联 std::string "/templ..."、
  +0x30/+0x38 双指针同指 self+0xC0 内嵌子对象、+0x160=7）；MainWorldProxy @ 0x137B3F730
  （+0x30 → 0xC3... 动态槽表区）；**ScriptBridgeBlock 编辑态 0 存活实例**（此前 3 个"实例"全是伪影）。
- **静态分析修正**：SB slot24"转发 this+0x18"不成立——+0x18 实为数据（0xE2FDD2E0）非指针；
  内嵌对象在 +0x30（self+0xC0 处）。后续探针以 +0x30 为内嵌对象基点。
- 性能：2433MB 扫描冷态 ~2.5s、热态 ~0.9s。

### 真机实测结论（2027-01-01，v2.6.1，地图 31024076992189 编辑态）

- **vtable 算术交叉验证**：ScriptBridge/ScriptBridgeBlock 运行时 vtable 指针之差
  精确等于静态 RVA 差 0x510，推得运行时模块基址 0x7FFCDB4D0000 —— RTTI→运行时地址链路闭环。
- **真实例（修复后稳定）**：ScriptBridge @ 0x137CE09D0（+0x10 内联 std::string "/templ..."、
  +0x30/+0x38 双指针同指 self+0xC0 内嵌子对象、+0x160=7）；MainWorldProxy @ 0x137B3F730
  （+0x30 → 0xC3... 动态槽表区）；**ScriptBridgeBlock 编辑态 0 存活实例**（此前 3 个"实例"全是伪影）。
- **静态分析修正**：SB slot24"转发 this+0x18"不成立——+0x18 实为数据（0xE2FDD2E0）非指针；
  内嵌对象在 +0x30（self+0xC0 处）。后续探针以 +0x30 为内嵌对象基点。
- 性能：2433MB 扫描冷态 ~2.5s、热态 ~0.9s。

## 3.13 v2.7：直调基建（/probe + /callv）与首个原生直调闭环

### /probe（v2.7）
任意地址只读读（RPM self，坏页结构化失败）。真机价值立现：
- 解码 SB 实例 `+0x30` → 指向堆内自引用槽表（非模块 vtable 的多态对象）——
  修正了"slot24 转发内嵌对象"的静态推断；
- vtable 指针探测 `module_rva` 直通验证（0x39a42c8 精确回溯）。

### /callv（v2.7.1 → v2.7.2）
- v2.7.1 原始模式只校验"func 在模块内"——**手工偏移（slot25 RVA+0x1b0）执行了指令中段，
  崩掉了游戏**（唯一的崩溃事件，根因清晰）；
- v2.7.2 槽模式成为唯一推荐：`name=Class&slot=N` → 桥内从 RTTI 类运行时虚表内存取函数地址，
  先校验 `obj->vtable` 属于该类（not_instance），杜绝手工地址；
- **真机闭环（地图 31024076992189 编辑态）**：MainWorldProxy @0x137553450
  - 槽 25（`mov rax,[rcx+8]; ret`）：ret == RPM 真值 `[obj+8]`，**MATCH**；
  - 槽 15（复合 getter `(inner->0x16c<<12)^inner->0x168`）：ret 与 RPM 逐字段计算**精确 MATCH**；
  - not_instance 护栏实测生效；原生调用耗时 **0.2~0.5μs**（HTTP 往返 ~7ms 占大头）；
- 语义副产品：MainWorldProxy 是薄代理（真实对象 `this+0x8`）；`inner+0x168/0x16c`
  两值跨进程实例稳定（疑似地图常量），slot15 是确定性纯函数——直调约定完全可信；
- 方块写入路径排查：SetBlockTickCommand / TLFrameEventSetBlock / BlockBaseTable /
  ScriptBridgeBlock 编辑态全部 0 存活（命令类为瞬态对象），批量写直调的目标类待下一轮定位。

## 3.14 智能体急速调用（Python/MCP 层，v2.7.6 之后，不改 DLL）

底层原生写块已到 3.9µs/格，剩余瓶颈是**智能体每完成一个建图任务所需的工具调用轮次**。本轮在纯 Python/MCP 层落地三件事：

- **内容哈希资产登记表**（`minworld_mcp/asset_registry.py`，`runtime/asset_registry.json`）：
  key = `sha256(源文件)` + 打包变体（`format|target_height|flip_z`），值 = 已导入的 `model_str`/`asset_id`。
  `run_full_import` 命中即走既有 `set_model` 快路径，跳过打包、FGUI 点击、文件框、`sleep(1.5)+sleep(5.0)`、全盘 `rglob` 与候选试探。
  `mw_model_quick` 在缓存 ID 挂载失败时自动 `forget` 坏记录并降级完整导入（自愈）。
- **一次调用闭环**：`mw_model_quick`（查表→导入/复用→挂载，返回 `elapsed_ms` 与 `next`）、
  `mw_scene_commit(confirm=true)`（声明式提交方块数组/box + 模型挂载 + 可选传送；自动分片 ≤20000；
  `not_instance` 时自动刷新 World 句柄重试一次）、`mw_asset_registry`（查已导入 ID）。
- **会话级句柄缓存与返回自带下一步**（`minworld_mcp/session_cache.py`）：
  按 `pid|lua_state|version` 缓存 World 实例地址与 `slot_policy` 体检结果，游戏重启自动失效；
  `_respond` 对 `mw_native_block_write` / `mw_model_import_auto` / `mw_native_objects` / `mw_open_map`
  注入 `next` 提示，减少试探性调用。缓存命中数随 `mw_native_slot_policy` 返回。

**真机验证（pid 31484，地图 31024076992189）**：World 首次扫描 2094ms，第二次缓存命中；
`mw_scene_commit` 5 格写块总耗时 9ms（104µs 引擎侧），逐格 `GetBlockID` 回读全 605；
MCP 工具 confirm 守卫与坏句柄刷新路径通过，106 个测试全过，工具总数 86。

### 3.14.1 事件驱动导入（第 ③ 项，未命中哈希时消除固定等待）

`minworld_mcp/import_events.py` 用进程级单例 `ImportEventWatcher` 订阅游戏模型目录的
Windows `ReadDirectoryChangesW` 事件（20 个目录、零轮询、daemon 线程），替代原导入流程中的
`time.sleep(1.5)` + `time.sleep(import_wait_sec=5.0)` + 两次全盘 `rglob`：

- `wait_first_event`：`fill_file_dialog` 后首个相关文件事件即推进，超时 `import_start_timeout_ms=1500`。
- `wait_for_import`：首个事件后连续 `import_quiet_ms=400` 静默即判定落盘完成，超时 `import_event_timeout_ms=12000`；
  期间只做一次全盘快照，结果通过 `find_new_model_candidates(after_snap=...)` 复用，不重复扫描。
- 后端不可用时自动退回原固定 `sleep`，保证不退化；`mw_asset_registry` 返回 `import_events` 状态便于自检。
- 同步修复两处既有 bug：剪贴板 `r2_` 分支的 `mstrs` 未定义、`_finish_ui_import_steps` 的 `apply_after` 未透传。

**真机实测**：事件 0ms 捕获、`wait_for_import` 501.7ms 静默返回（含 94.2ms 快照）、候选 ID 正确提取；
对比原固定 6.5s + 两次全盘扫描（~416ms），导入等待从秒级降到 ~0.5s。114 个测试全过。

**遗留（非本轮范围）**：完整 UI 导入的 profile 步骤 `{"text": "模型"}` 在资源库弹窗里当前匹配不到，
需后续按实际 FGUI 树重标定 `before_file_dialog`；事件驱动层与该 UI 导航解耦，可独立复用。

### 3.14.2 导入路径 FGUI 树重标定（v3 profile）

实测迷你世界 2.8.1 FGUI 树，原 profile 的「资源库 / 模型 / 新建 / 导入」均为误匹配（点到背包弹窗的
`libBtn` / `lbl_name` 与列表里的「导入过」文本）。真实路径为：

```
btn_reslib (groot/0/6/15/1/1, GButton)          → 打开资源库（默认「背包」tab）
m2_cloudBtn (text='云资源', GButton)             → 切「云资源」tab（此时默认分类即「模型」）
n2 (text='新增', GText, groot/2/0/1/5/2)        → 新增弹窗
text='导入本地资源' (groot/4/3/5/0/2)           → 系统 choose file 对话框 (#32770)
```

- `resource_import.default.json` 升 v3，4 步全部带精确 `fgui_name`/`fgui_cls`/`text` 约束，`after_file_dialog` 清空（避免误点无关弹窗的「确定」）。
- `fgui_client` 新增 `fgui_path`/`fgui_root`/`fgui_cls` 选择器和「模态文件对话框导致的 ui_act 超时」容错（检测到 `#32770` 文件框即视为点击成功）。
- `winops.find_file_dialog` 识别游戏 Chromium 层的 `"choose file"` 标题，并支持按 `pid` 优先匹配游戏进程对话框。
- 真机验证：`run_full_import("box.obj")` 4 步全部 `ok=True`，`click_import_local` 弹出文件框，填包成功，事件驱动等待正常执行。
  示例包 `box.obj/box.png` 未产生落盘模型（导入工具 `data/ugc/tools/ModelImport` 已解压，待换真实合规模型包验证格式），与 FGUI 标定解耦。120 个测试全过。

### 3.14.3 真实带材质/贴图 .obj 导入闭环（v4 profile + 资源 ID 捕获）

实测迷你世界 2.8.1（2027-01-01）：
- **文件框只吃模型文件本身**：`choose file` 过滤器为 `*.fbx;*.bbmodel;*.obj;*.glb`，传 `*_import.zip` 会提示
  「哎呀，文件不能正常解析..」。`prepare_model_package` 改为直接返回原始模型文件（`obj_direct` 等），不再打包 zip。
- **转换器**：选定 `.obj` 后游戏调 `data/ugc/tools/ModelImport/ModelImportExe.exe "<launcher>/UgcAssetCache/GameObject/upload<ts>/ModeImportSetting.ini" Binary`，
  异步产出 `<base>.importer/.mesh` + 贴图，随后弹「导入设置」FGUI 面板（`groot/3/1`，`ComponentParamAutoGen`）。
- **就绪判据**：「导入设置」文本节点常驻 FGUI 树（关闭时也 `visible=true`），不可作就绪信号；`btnOk = groot/3/1/4`
  仅在面板就绪后出现 → `resource_import.default.json` 升 v4，`after_file_dialog = [fgui_wait groot/3/1/4, fgui_click groot/3/1/4 text=确定]`。
- **资源 ID 唯一读取点**：`LoadResourceLibModel_UGC(nil,nil,nil)`（`importer.list_imported_models()`）返回
  `{id='importmodel_s_<resId>', resId='s_<snowflake>', modelname=<名称>, resType=4, resourceStatus=0}`；
  落盘文件均为哈希名不含 ID。`mw_model_set` 接受 `importmodel_s_…`（裸名 `crate` 被 `Actor:ChangeCustomModel` 拒）。
- **登记表只收已验证 ID**（`asset_registry.record_import_result`）：`model_str_used`（applied）或本次导入新增捕获的
  `imported_model`（imported）；**绝不**把 `model_str_candidates` 兜底写入（曾把 crate 的 ID 错登记给 lantern）。
  `imported_before` 基线须在选完文件、点「确定」之前采样（列表加载有延迟，过早/过晚都会误判）。
- **真机结果**：`runtime/models/crate.obj`（1.6×2.0×1.6 木箱，256×256 贴图）手动全流程成功：资源库「自定义」出现 `crate`
  （角标审核中）→ `importmodel_s_601249875678605317` → `set_model` accepted；旧引擎会话中同一流程的自动化可跑通。
- **阻塞（未解决）**：首次导入成功后，该账号/会话再发起任何导入（含重启游戏进程、换回已验证的 `crate.obj`、移走/还原工具目录）
  均不再拉起转换器：不生成 `UgcAssetCache/GameObject/upload<ts>`、无 `ModelImportExe.exe` 进程、面板空白（无 `groot/3/1/4`）、
  Lua 全局回调 `UGCImportFBXModelCallback` 从未触发。疑似游戏侧对「审核中」自定义模型的数量/状态限制（待审核通过或换账号再验）。
