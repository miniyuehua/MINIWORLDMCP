# 迷你世界 UGC3.0 Lua 沙盒 API 逆向记录（真机实测）

> 环境：PC 客户端 1.62.0（`MiniGameApp.exe`，管理员 High IL），地图 `w31024076992189`，脚本以
> `create_script_component(run_env="run_and_edit")` 挂到世界节点执行。
> 结论全部来自真机运行结果（通过 `Chat:SendSystemMsg` 把探测结果发回屏幕读取）。
>
> **2026-12-31 更新**：基于 `Chat:SendSystemMsg` + 截屏 OCR 的「聊天读回桥」已**退役并删除**（`lua_eval.py` / `lua_runner.py` / `test_lua_eval.py` 与 `rapidocr-onnxruntime` 依赖已移除）。
> 现在 **主 IO 通道是注入式原生桥**（`mw_bridge.dll`，`127.0.0.1:7801`，协议 v2：同步 Lua 结果回读 / 日志环 / 会话 / 批处理 / API 反射 / 超时保护，见 `docs/native_bridge.md`），
> 游戏内置 `http://127.0.0.1:7800/mcp` 的 JSON 调用作为**编辑器数据模型的补充通道**（见 `docs/7800_io_bridge.md`）；
> `mw_lua_run` 优先走原生桥同步回读，仅桥不在线时回退「7800 写脚本并触发执行」的提交。

## 1. 沙盒里真正可用的东西

| 名称 | 类型 | 说明 |
| --- | --- | --- |
| `World` | table | 86 个成员，世界相关 API |
| `Player` | table | 99 个成员 |
| `Actor` | table | 91 个成员 |
| `Block` | table | 44 个成员 |
| `Chat` | table | 2 个成员，`Chat:SendSystemMsg(msg)` 可用（`Chat` 是唯一向外交互的现成出口） |
| `Data` | table | 7 个成员：`Array`(table)、`DoPackBluePrint`(function)、`GetValue`(function)、`IncreaseValue`(function)、`Map`(table)、`SetValue`(function)、`Table`(table) |
| `math` / `string` / `table` / `os` / `require` | 标准库 | `os` 仅保留 `time/date/clock` |
| `loadstring` | 函数对象，**调用返回 nil** | 实测 `local f, e = loadstring("return 1")` → `f=nil, e=nil`，不能用它编译字符串代码 |
| `load` / `dofile` | 存在但不可依赖 | `dofile` 在不同探测中表现为 function / nil，行为不稳定 |
| `Script:DoPeriodicTask` | 存在但**未观察到回调执行** | 0.5s 间隔发送 6 条测试消息，10 秒内一条都没发出；不要把周期任务当作可靠机制 |
| 标准库 `pairs(_G)` | 只返回 `_G` 自身 | 环境是代理表，不能枚举全局名 |

### `Data` 对象

- `Data.Table` 有 15 个表格方法：`GetRowIndex, GetRowIndexs, GetColIndex, GetTableColKeys, UpdateAllValue, Clear, InsertValue, GetValue, SetValue, GetAllValue, GetCols, GetRows, RemoveRow, InsertValueByRow, GetValuesByCol`。
- 官方 API 是三参数 `Data:SetValue(varId, playerId, value)`（全局变量传 `nil`），`Data.GetValue(varId, playerId)`；此前少传参数导致误判。
- 用 7800 `create_table_var(id="mw_io_probe", row_count=2, columns=[{name:"v",type:4}])` 建表变量后，补齐三参数仍失败：
  `Data.Table:SetValue("mw_io_probe", nil, 1, "v", "HELLO")` → `false`（换 scope=0/1/2、列名/列号都一样）；`Data.Table:GetRows` 可读回行数、`Data.Table:GetValue` 返回 nil。
  **结论不变：编辑态 `run_and_edit` 下变量写入不可用**，且 `varlib.vardata` 为加密 blob，不能作为回读通道。

## 2. 被沙盒剥掉的能力（全部实测为 nil / 不可用）

| 能力 | 实测结果 |
| --- | --- |
| `io.open` / `io.write` / `io.read` / `io.popen` / `io.lines` | 全为 **nil**（`io` 表存在但没有成员） |
| `getStdioRoot` / `SaveToFile` / `ReadFromFile` | **nil** |
| `os.execute` / `os.getenv` / `os.remove` / `os.tmpname` | **nil**（仅 `time/date/clock` 存活） |
| `package.path` | nil（`package` 表存在） |
| `print` / `printError` | 不写入任何可找到的日志文件（全盘搜不到输出 token） |
| `getfenv` / `setfenv` | **nil** |
| `debug.getfenv` / `debug.getregistry` / `debug.getinfo` / `debug.getlocal` | 全部 **nil**（`debug` 表虽然存在，但已掏空核心函数） |
| `_G["File"]`, `JSON`, `Http`, `Socket`, `Logger`, `Store` 等 | 全部 nil |

因此：**`D:\花生搬家\miniworldLauncher\libSandboxGame.dll` 里能看到 `io_open/io_write/SaveToFile/ReadFromFile/getStdioRoot/os_mkdir/dofile` 等字符串（来自 tolua 绑定表，共约 296 个函数名、905 个变量名），但它们没有暴露到本版本的脚本环境。**

## 3. 唯一可用的数据出口：`Chat:SendSystemMsg`

真机观察到的行为（决定了读回桥的设计）：

1. **显示行数上限约 6 行**（1280×720 窗口）。连续发 8 条消息，屏幕上只剩最后 6 条。
2. **消息只显示 8~10 秒**，之后自动消失（期间再发新消息会刷新/挤出旧消息）。
3. **聊天过滤会脱敏**：连续数字串（如 16 个 0）会被整段替换为 `*****`，随机字母串偶尔也会被替换成 `**`（敏感词/号码类匹配）。
4. 消息前缀固定显示为 `[房间]`，单行约容纳 20 个 ASCII 字符，超出自动折行。

## 4. 读回桥（`mw_lua_run`）的协议设计

因为沙盒没有文件 IO，只能把「执行结果」经聊天栏 + 截屏 OCR 运回 Python：

```
Python → 官方 MCP create_script_component(uiid=mw_mcp_runner, code=模板+用户代码)
       → 游戏重起该组件 → OnStart 里 pcall(function() <用户代码> end)
       → 结果 "OK\t<文本>" 或 "ERR\t<错误>"
       → 加 1 字节随机 salt（os.time()*37+os.clock()*997），全部字节 += salt 模 256 扰码
       → 16 字母无数字字母表 (ghijkmnopqrstuvw) 每字节编 2 字符
       → 每 4 字节数据 + 1 字节校验 → 10 字符，按两字符一组空格分开
       → 每块一条消息： Q<run><块字母>:xx yy zz ww vv
Python ← 截屏 × N → 裁剪聊天列 → RapidOCR → 取最后一批匹配的 run 前缀 → 校验并解码
```

- `run` 是每次调用随机挑的 a-z 字母（避开屏幕上正显示的 run），防止读到上一次残留结果。
- 每块自带校验字节，丢字/被星号化/OCR 错字都会被检测到并触发重试。
- 单次最多 5 块 = 20 字节，其中 1 字节 salt + 3 字节 `OK\t` → **返回值最多约 16 个 ASCII 字符**。
- 重试 = 用新 run 字母 + 新 salt 重新提交（载荷文本变化，可躲开确定的过滤词和 OCR 系统误差）。

实测成功回读的例子：`"hello world"`、`2`、`3.14159`、`table`（`type(Player)`）、`table: 0x032`（`tostring(World):sub(1,12)`）、Lua 报错 `:21: boom`。单次成功通常 1~4 次尝试、耗时 3~20 秒；受 OCR/过滤影响会有失败，属于**实验性、低频**通道。

## 5. 备选方案对比

| 通道 | 方向 | 可行性 | 备注 |
| --- | --- | --- | --- |
| 文件桥 `io.open/SaveToFile` | 双向 | ❌ | 本版本沙盒无文件 IO |
| `Chat:SendSystemMsg` + 截图 OCR | Lua → Python | ✅（实验性） | 已实现 `mw_lua_run` |
| 官方 MCP `create_script_component` 改代码重跑 | Python → Lua | ✅ | 每次提交会重启脚本组件；不能对同一实例做增量 RPC |
| 官方 MCP 118 工具 | Python ↔ 编辑器/资源 | ✅ 稳定 | 控制面主力，见 `official_mcp_7800.md` |
| 提权输入小助手 + 键鼠 | Python → 游戏 | ✅ | 需要用户手动以管理员启动一次；见 README |
| `Data:SetValue` 持久化 | Lua → 磁盘 | ❌（当前模式返回 false） | 且存储文件未找到可读落盘 |


## 6. 已退役：聊天读回桥（2026-12-31 移除）

第 4 节的 `Q<run><块字母>:...` 协议、`mw_lua_run` 的截屏 + OCR 读回实现已整体删除，原因与替代方案：

- 7800 的 118 个工具全部面向编辑器数据模型，**没有读取 Lua 运行时状态/返回值的接口**（`resources/list`、`prompts/list` 也不存在）；
- 逐条验证过的候选回读介质（`Data` 变量、`varlib.vardata`、`roles/*.p`、`wglobal.fb`、`*.uprefab`、其它端口、Lua 网络/文件全局）全部不可用或为加密二进制，详见 `docs/7800_io_bridge.md` §3；
- 聊天通道本身的上限（~16 ASCII 字符、约 6 行、8~10 秒消失、过滤星号、OCR 误差）使它在工程上不划算。

替代：

| 需求 | 现在怎么做 |
|---|---|
| 读地图/资源/预制体/节点组件/UI/蓝图状态 | `mw_7800_status` / `mw_7800_resources` / `mw_7800_prefabs` / `mw_7800_ui` / `mw_7800_blueprints`（纯 JSON，秒级） |
| 写脚本/改配置/摆蓝图/建节点组件 | `mw_7800_script_set` / `mw_7800_node` / `mw_7800_component` / `mw_7800_property_set` / `mw_7800_blueprints` |
| 让游戏执行一段 Lua 做动作 | `mw_lua_run(code, confirm=true)`：7800 提交并触发 `OnStart`，只返回确认（约 0.35s） |
| 未封装的 7800 能力 | `mw_official_mcp_call(tool_name, arguments)` |

> **更新（同日）**：上述读回边界已由原生桥突破 —— `minworld_mcp/native/mw_bridge.dll`（随包资源） 手动映射进 `MiniGameApp.exe` 并 IAT hook 捕获游戏的 `lua_State*`，
> `mw_lua_run` 现在优先走原生桥（`127.0.0.1:7801`）同步读回完整 Lua 结果（`via: "native_bridge"`），桥不在线时才回退 7800 提交式。
> 详见 `docs/native_bridge.md`。
