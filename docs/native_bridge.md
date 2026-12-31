# 原生桥（native bridge）：进程内 DLL + 结构化端口

> 目的：7800 官方 MCP 只暴露编辑器数据模型，读不到 Lua 运行时状态。原生桥把一个小型 x64 DLL 映射进 `MiniGameApp.exe`，
> 捕获游戏自己的 `lua_State*`，在游戏 UI 线程执行 Lua 并通过 `127.0.0.1:7801` 同步返回**完整结构化 JSON**。
> 仅用于开发者 / 编辑模式（本插件为 3D 场景置入流程服务，不触碰反作弊对抗场景）。
> 真机实测：2026-12-31，游戏进程加载了 ACE 反作弊（`ace-base64.dll`、`vmprotectsdk64.dll`）与 `lua51.dll`。

---

## 1. 组件

| 组件 | 位置 | 职责 |
|---|---|---|
| 原生桥 DLL | `minworld_mcp/native/mw_bridge.cpp` → `minworld_mcp/native/mw_bridge.dll`（随包资源） | 协议 **v2.2**：IAT hook 捕获 `lua_State*`；子类化主窗口 WndProc + `WM_APP` 消息把 Lua 执行调回游戏 UI 线程；每连接一线程 + 任务队列；内存日志环、命名会话、批处理、API 反射、Lua 超时保护；**状态流**（事件长轮询 `/stream`、后台状态探针 `/watch` `/unwatch`、条件等待 `/wait`）；HTTP 服务只绑 `127.0.0.1:7801`，请求需 `X-MW-Token`；导出 `MwBridgeHookProc` 与 `MwBridgeSetConfig` |
| 提权注入助手 | `minworld_mcp/native_helper.py`（由 `tools/start_native_bridge_admin.bat` 启动；pip 安装后由 `launchers.py` 生成到 `<runtime>/tools`） | 管理员权限 TCP 服务（白名单操作）；执行三级注入链；通过 `MwBridgeSetConfig` 传入配置路径；自更新 `reload`；诊断 `modules/probe/hijack` |
| 客户端 | `minworld_mcp/native_bridge.py` | 读 `runtime/native_bridge.json`（端口 + 随机 token），访问全部 v2.2 端点；`health/capabilities/logs/stream/watch_list/watch_add/watch_remove/wait/api/lua/batch/reset_session/log_event/clear_logs` |
| 高层动作层 | `minworld_mcp/native_ops.py` + `resources/native_stdlib.lua` | Python 动作（玩家/传送/方块/模型/道具/通知/探测/本地地图列表 `list_maps`/进入地图 `enter_map`/状态快照 `game_state`）→ 隔离会话 `__mw` 中的 `__MW.dispatch(op, params)`；会话丢失自动重部署重试；方块分块任务 `job_status` |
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

## 3. DLL 能力（协议 v2.2）

- **捕获 `lua_State*`**：对每个加载了 `lua51.dll` / `luajit.dll` 的模块做 IAT hook（`lua_pcall`、`luaL_loadstring`、
  `luaL_loadbuffer`、`lua_resume`、`lua_gettop`），首次调用即记录 `lua_State*`；不同 `lua_State` 指针按 ≤8 个去重计数，`capture` 事件节流至最多 1 条/秒（v2.2 修复游戏多状态切换时每帧刷屏，曾累积 155k 条 / 25MB 日志）。注入后 `watch_thread` 每 500ms 重试安装 hooks（最长 5 分钟、幂等跳过已挂钩槽位），
  因此**不再需要用 7800 触发一次脚本执行**即可自动捕获状态（`ensure_injected` 仅在等待超时后把 7800 作为可选兜底）。
- **线程安全执行**：捕获到主窗口后子类化 `WndProc`；`POST /lua` 通过任务队列 + `WM_APP` 把请求投递到游戏 UI 线程执行
  `luaL_loadbuffer` + `pcall`。HTTP 服务为**每连接一线程**，Lua 运行期间 `/health`、`/logs` 等只读端点仍可毫秒级响应（实测慢 Lua 期间 2ms）。
- **结果 JSON 化**：多返回值；表递归深度 ≤4、每表最多 80 项；**键恰好为 1..n 连续整数的表输出为 JSON 数组**（混合/键值表保持对象，不丢键）；`userdata/function` 转类型名。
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
| GET | `/logs?since=&limit=&level=&event=` | 日志环游标分页；`level` 为最低级别过滤（debug<info<warn<error），`event` 精确匹配；返回 `{ok, next, oldest, count, truncated, logs}` |
| GET | `/api?path=&prefix=&depth=&limit=` | Lua API 反射 |
| POST | `/lua` | `{"code","session"?,"timeout_ms"?}` → `{ok, count, results, via}` |
| POST | `/batch` | `{"items":[str|{code,label,session,timeout_ms}...max 32],"session"?,"timeout_ms"?}` |
| POST | `/session/reset` | `{"session":"name"}` 或 `{"all":true}` |
| POST | `/log` | `{"level","event","msg","detail"}` 写智能体日志 |
| POST | `/logs/clear` | 清空日志环（`log_seq` 归 1） |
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
- **协议兼容**：`version="2.2"`，`protocol=2`；`features` 可逐项探测（`sessions/batch/api_reflect/logs/lua_timeout/stream/watch/wait`），`limits` 增加 `watches:32, watch_interval_ms_min:50, watch_timeout_ms_max:5000, stream_wait_ms_max:30000, wait_timeout_ms_max:60000`；客户端对旧版 DLL 会降级（缺日志/反射/状态流能力时相应工具返回结构化错误，不影响 `/lua`）。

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

## 4. 安全边界

- **助手**：`127.0.0.1` 随机端口 + 每次启动随机 192-bit Token（`runtime/native_helper.json` 限当前用户 ACL）；
  操作白名单 `ping / status / inject / shutdown / modules / reload / probe / hijack`；不接受任意命令。
- **DLL 白名单**：`inject` 只允许固定的随包路径 `minworld_mcp/native/mw_bridge.dll`（SHA-256 随结果返回）；目标进程名必须精确等于 `MiniGameApp.exe`。
- **自更新**：`reload` 由提权父进程以 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` 直接派生新助手（继承管理员令牌，无需再 UAC）。
- **原生桥端口**：只绑回环、必须 Token；先鉴权再读请求体（401 不读取 body），`Content-Length` > 4 MiB 直接 413，并发连接上限 64（超出 503），每连接收/发超时 15s；DLL 不做文件/网络外连，不读写磁盘（除配置/日志路径外）。
- **线程安全**：Lua 只在游戏 UI 线程执行（`WndProc` 子类 + 任务队列 + `WM_APP`）；任务泵用 `compare_exchange` 防重入/并发竞态，`g_hwnd` 为原子变量；若找不到主窗口则返回 `stage:"nowindow"`，绝不从工作线程直接调用 Lua（LuaJIT 状态非线程安全）。
- **UAC 流程**：用户双击 `tools/start_native_bridge_admin.bat`（按 `%~dp0` 定位，可随仓库放到任意路径/盘符）→ 同意 UAC；之后本会话内无需再操作。pip 安装场景由 `launchers.ensure_launcher_bat("native_helper")` 生成到 `<runtime>/tools/start_native_bridge_admin.bat`（与仓库内文件名一致）。
- **自动注入**：提权助手在线期间，MCP 会自行完成注入——启动时后台监视（默认每 8s，`MW_AUTO_INJECT=0` 关闭、`MW_AUTO_INJECT_INTERVAL` 调整）发现桥不可达立即 `inject`；`mw_lua_run` / `mw_native_lua|session|batch|api` / 各玩法工具执行前也会尝试一次；游戏重启后自动重新注入。失败节流（注入失败 20s 冷却、助手离线 45s 退避），不会拖慢热路径；`mw_native_status().auto` 暴露 {enabled, watcher, last_ok, last_reason, last_error, attempts, injected}。自动路径绝不使用 7800 兜底（`trigger_state=False`）。唯一必须由人完成的是同意 UAC 启动助手（OS 权限限制）。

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
