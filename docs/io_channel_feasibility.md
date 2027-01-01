> **【历史归档 · 早期 IO 可行性调研】** 早期在 7800 / FGUI / 文件桥之间的可行性对比。当前工程已收敛为**单一主通道 7801 原生桥 + 纯 Lua/C++ API**（UI 驱动与 7800 重复客户端已删除）。本文仅作决策历史证据保留，现役工具与路径请查 `docs/capability_index.md`。

# 高效 IO 通道与 mod 机制可行性调研（真机实测）

> 日期：2026-12-31　环境：PC 客户端 1.62.0（`MiniGameApp.exe` 运行中，PID 25536），地图 `w31024076992189` 试玩运行态，正式服/单机均同构。
> 所有结论来自本机安装目录 / 数据目录静态检查与真机探测。

> **后续（2026-12-31）**：本报告的提速建议最终未采用——聊天读回桥被整体退役删除，改用 7800 官方 MCP 的结构化 JSON 作为 IO 主通道（见 `docs/7800_io_bridge.md`）。
> 补充实测：官方 API 的 `Data:SetValue` 为三参数 `(varId, playerId, value)`，但补齐参数后编辑态 `run_and_edit` 下 `Data.Table:SetValue` 仍返回 `false`；7800 的 118 个工具也不含任何运行时状态读回接口。

## 0. 结论摘要

| 设想 | 结论 | 依据 |
| --- | --- | --- |
| 做可安装的 mod 暴露高能力端口 | **不可行** | 迷你世界 mod 是内容包（行为 JSON + 资源 + prefab + 可视化触发器/AI 树），没有原生扩展/插件加载口；`.mod` 里出现的 `.lua` 只是 AI 行为树自动生成脚本（bbconfig/blackboard/btree.lua），且压缩包加密 |
| 沙盒 Lua 里藏有网络/文件 API | **未发现** | `require` 是永远返回 nil 的空壳；`gethttpServer / CloudService / MCPBackend / Http / Socket / Network / jsonxx / cjson / WebSocket / GameApp` 全为 nil；唯一新增全局是 `json`（encode/decode） |
| 用 Data / 表变量做结构化回写 | **不可用** | 即使在官方 `create_table_var` 创建同名变量后，`Data:SetValue` 仍返回 `false`、`GetValue` 为 `nil` |
| 游戏还有别的本地端口（调试/WS） | **没有** | `netstat` 实测游戏进程只监听 `127.0.0.1:7800` |
| 现有聊天读回能提速 | **能，且是当前最优解** | 同信道换本地字形模板匹配（弃 OCR）+ 用满 6 行，预计吞吐提升 4~8 倍、成功率先接近 100% |

**一句话**：mod 路线走不通；沙盒边界没有漏洞可挖；高能力通道就是 7800 官方 MCP（结构化、秒级），Lua→Python 读回只能走屏幕，但可以把读回做得比现在快一个数量级。

---

## 1. mod 机制拆解（实测）

### 1.1 安装位置与格式

- 已安装 mod：`%APPDATA%\miniworddata112\data\ugc\mods\*.mod`（本机 3 个，如 `30623161-..._179.mod` 24.6MB、`7846d06a-..._10.mod` 840KB）。
- `.mod` 是 **ZIP 归档**（首 4 字节 `PK\x03\x04`），但**所有条目加密**（Python `zipfile` 读取报 `encrypted, password required`），无法直接读明文。
- 解包条目类型统计（24.6MB 的 mod，共 1281 条）：`.db` 378、`.backups` 67、`.trigger` 67、**`.lua` 60**、`.uprefab` 49、`.png_` 42、`.proj` 26、`.size` 26。
- 顶层只有三个目录：`assets/`（AI 树、蓝图 `.vbp`）、`logic/`（可视化触发器工程：`workspace.db / actor.db / trigger.db / varlib.vardata`）、`prefabs/`（item/block/status 的 `.uprefab`）。
- 其中 60 个 `.lua` 全在 `assets/ai/<数字id>/code/` 下，固定三件套 `bbconfig.lua / blackboard.lua / btree.lua` —— 是 **AI 行为树脚本**，由 AI 系统生成并加载，不是通用插件入口。

### 1.2 地图内 mod 目录（数据驱动包）

地图目录 `...\data\w31024076992189\mods\` 与内置 `...\data\mods\bigbigworld_0.6_*` 同构：

```
mods/<pack>/
├── pack_manifest.json
├── behavior/            # 纯 JSON：actor / block / item / crafting / furnace / shop / task / recipe / biome ...
└── resource/            # textures / models / sounds / shader
```

Minecraft Bedrock 风格的 behavior + resource pack，**全是数据**。

### 1.3 结论

- mod 能改的是：方块/物品/配方/生物行为/商店任务/资源贴图/模型/触发器图/AI 树。**改不了引擎代码，也不能注册原生插件或开放端口**。
- 安装目录里的 `libpluginruntime.dll`（`UGCLuaRT`、`RenderDocPlugin`、`MiniShaderPlugin` 等字符串）与 `libMiniPlugins.dll` 是**引擎自带插件运行时**，不是用户 mod 加载器；自写 DLL 注入属于绕过反作弊（进程带 `AntiCheatExpert`），本工程安全边界不做。

---

## 2. 沙盒 Lua 真机探测（本轮新增，均可复现）

探测方式：`mw_lua_run`（官方 MCP 改写 `mw_mcp_runner` → `pcall` 执行 → 聊天读回 ≤15 字符/次）。

### 2.1 `require` 是空壳

```lua
-- 12 个模块名：json jsonxx cjson socket mime lfs http CloudService
--              luascript.ugc.mcp.tools luascript.ugc.mcp.client ugc.mcp mcp
-- 结果：12 个 pcall(require, name) 全部成功，返回值全部为 nil
-- 对照：require("nonexistent_xyz_123") → 同样成功返回 nil
return "111111111111"   -- pcall 全 true
```

→ 沙盒里的 `require` 对任何名字都不报错、只返回 `nil`，**无法加载任何内部/外部模块**。

### 2.2 全局变量

从 `libSandboxEngine.dll` / `libSandboxGame.dll` / `libMiniPlugins.dll` 字符串里提取的可疑名字，逐个查 `_G[name]` 类型（n=nil）：

| 名字 | 类型 | 名字 | 类型 |
| --- | --- | --- | --- |
| `gethttpServer` | nil | `CloudService` | nil |
| `MCPBackend` | nil | `jsonxx` | nil |
| `cjson` | nil | `Http` | nil |
| `HttpService` | nil | `Network` | nil |
| `Socket` | nil | `WebSocket` | nil |
| `GameApp` | nil | **`json`** | **table（`encode` / `decode` 两个 function）** |

→ DLL 里的 `CloudService` / `"[sandbox http]"` 是 C++ 侧内部实现与网络请求日志串，Lua 层完全不可见，**唯一新增的只有本地 `json` 编解码**。

### 2.3 对象成员扫描

- `World`（86 成员）：按 http/url/net/socket/file/save/load/read/write/log/print/open/send/clip/cloud/mcp/script/eval/exec/call/debug/data/json 关键词位图扫描，仅命中 1 个含 `read` 的成员（名字因 15 字符读回上限两次均读回失败，待后续确认）。
- `Player`（99 成员）：命中 11 个，直接枚举首个为 `ForceOpenBox`（UI 类方法）；按关键词单独计数：`log=3, open=7, send=1, print=0, clip=0, mcp=0` —— **没有剪贴板/HTTP/文件类成员**。
- `Actor`（91 成员）：扫描返回读回失败两次（OCR 侧问题，非脚本报错），结论待补。

### 2.4 回写通道 `Data`

- 用官方工具创建表变量：`create_table_var(id="mw_io_probe", name="mw_io_probe", scope=1, columns=[{name="v",type=4}], rows=[["HELLO"]])` → `created=true`。
- 随后 Lua 执行：`Data:SetValue("mw_io_probe","WORLD")` → **`false`**；`Data:GetValue("mw_io_probe")` → **`nil`**。
- 落盘对比：执行前后地图目录只有 `resourceList.data`、`s_worldObject_edit.uprefab`、`mw_mcp_runner.script` 三个文件变化（都是脚本组件更新本身），**没有任何 vardata 文件被 Lua 写出**。

→ `Data` 在 `run_and_edit` 模式下不可用，不能作为持久化读写通道。

### 2.5 本地端口

`netstat -ano`：游戏进程 PID 25536 只监听 `127.0.0.1:7800`，**无第二个 HTTP/WS/CEF 调试端口**；安装目录虽然有 CEF（`cef.pak`、`MicroMiniforWebBrowser.exe`），但未开 `--remote-debugging-port`。

---

## 3. 通道对比与推荐

| 通道 | 方向 | 实测吞吐/稳定性 | 评价 |
| --- | --- | --- | --- |
| 官方 MCP 7800（HTTP JSON-RPC） | Python ↔ 编辑器/资源/预制体 | 单次 ~1s，结构化 JSON，118 工具 | **唯一高效主力通道**，`create_script_component` 相当于免费的 Python→Lua 写路径 |
| Chat + 截屏 OCR（现 `mw_lua_run`） | Lua → Python | ≤15 ASCII 字符/次；1~4 次尝试；3~20s | 可用但慢，受过滤/OCR 影响；实验级 |
| **Chat + 本地字形模板匹配（建议改进）** | Lua → Python | 同屏 6 行 × 每行 ~20 字符 ≈ 30 字节/轮，免 OCR/免重试 | **性价比最高**：同一信道，只替换解码器，预计 4~8× 吞吐、成功率近 100% |
| Data / 表变量 | Lua → 磁盘 | `SetValue=false` | 不可用 |
| mod / 原生 DLL 插件 | — | 无加载口；注入违安全边界 | 放弃 |
| CEF / 调试端口 | — | 未开放 | 不可用 |

---

## 4. 下一步建议

1. **优先**：把 `lua_eval` 的解码从 RapidOCR 换成**字形模板匹配**（聊天字体固定、背景可估计；已有大量真机截图可作为模板来源），并用满 6 行，去掉 salt 扰码只保留校验字节；预期单次能带 ~30 字节结构化文本，且可做「请求-响应」复用同一组件减少重启等待。
2. 继续挖官方 MCP 的结构化读回：`get_resource_info(include_fileData=True)` 目前未返回脚本文本（可再试参数组合）；`save_prefab` 能把 `.uprefab` JSON 写盘，可作为**编辑器侧**状态回读的现成落盘路径。
3. 若要用 AI 行为树 Lua（mod 里的 `btree.lua`）：需先验证其运行沙盒是否与脚本组件同一套限制（预期同样无 io/socket）。
4. **放弃**「mod 开端口」路线，把精力放在模板匹配读回 + 官方工具编排层。

## 5. 探测副作用

- 地图中新增表变量 `mw_io_probe`（全局 scope、1 列 1 行、值 `HELLO`）；官方工具集没有删除表变量的接口，**可在编辑器变量面板手动删除**，不影响其它功能。
- `mw_mcp_runner` 组件被正常更新为常规模板代码（既有机制）；已关闭游戏内 Esc 菜单回到试玩画面。
