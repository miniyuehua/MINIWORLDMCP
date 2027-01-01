# BlockOperation 写路径逆向（阶段 1：语义画像）

> 2027-01-01 · 基于 libSandboxGame.dll（73585152 B, base 0x180000000）+ libSandboxEngineDriver.dll 静态反汇编
> 工具：`tools/thunk_map.py`（新增）、`tools/blockop_disasm.py`（新增）

## 1. 重大架构发现：混淆跨 DLL 导入

libSandboxGame.dll 的绝大多数虚表槽**不是本 DLL 代码**，而是 6 字节 FF25 间接跳转 thunk：

```
虚表槽 → jmp qword ptr [rip+d] → IAT 槽（.rdata 0x349a000~0x34a6xxx）
       → 兄弟 DLL 导出函数（导出名混淆，如 "EvD5fZb843pkbVSBGA4tErmkEF24BNP5l"）
```

- 共 31 个导入 DLL：libSandboxEngineDriver / libMiniBlock / libEngine / libMiniBaseEngine / libtolua / lua51 等。
- 导入名在文件中是混淆字符串（.rdata 末尾 0x3e88e00~0x3ee7000 约 400KB 名字池）。
- 含义：**引擎核心方法体大量位于兄弟 DLL**，纯静态分析 libSandboxGame.dll 会"丢失"这些函数体。
- `tools/thunk_map.py` 已实现全链路解析：vtable → thunk → IAT 槽 → 导入 DLL + 名字 → 兄弟 DLL 导出表 → 真实 RVA → 反汇编。
- 对 L1 直调无影响：运行时 IAT 已解析，`/callv` 槽模式读运行时虚表照常工作。

## 2. BlockOperation 双虚表（COL/RTTI 验证）

| 虚表 | RVA | RTTI | 实现分布 |
|---|---|---|---|
| 主虚表 | 0x37b19a8 | `.?AVBlockOperation@@`（COL 0x3a989b8） | 136/139 槽 → libSandboxEngineDriver.dll；尾部槽 133-138 为本 DLL 的 Inner_* |
| 第二基类虚表 | 0x37b1e08 | `.?AVBlockOperation@@`（COL 0x3a98ac0） | 全部 thunk → libSandboxEngineDriver.dll |
| StreamBuffer 虚表 | 0x37b1e18 | `.?AVStreamBuffer@MNSandbox@@`（COL 0x3a98c68） | 18/20 槽 → libSandboxEngineDriver.dll |

注意：主虚表跨 0x37b19a8~0x37b1df8（139 槽）；0x37b1e00/0x37b1e10 分别是
BlockOperation 第二基类与 StreamBuffer 的 COL。
VT2 后紧跟 BlockOperation **方法名字符串表**（0x37b1eb8~0x37b2000，rip 相对引用唯一）。

## 3. 方法名金矿（0x37b1eb8 起）

```
Inner_PlaceBlock          Inner_PlaceBlockVec      ← 批量放置（L1 主目标）
Inner_DestroyBlock        Inner_DestroyBlockVec
Inner_MoveBlock           Inner_MoveBlockVec
SetTwoBlockSizeData       SetFourBlockSizeRectangle
SetBlockUpAndDown         SetLong3Width2Height1BlockSize
SetTwoBlockSizeDataInWall SetLong2Width1Height1BlockSize
SetFourBlockSizeDataSqua
```

每个名字在 .text 恰好一处 rip 相对引用（注册/自识别用）。

## 4. 写路径调用链（libSandboxGame.dll）

```
Inner_PlaceBlock      0x21dbbd0（.pdata 边界 0x21dbbd0-0x21dbdac）
Inner_PlaceBlockVec   0x21dbdb0（0x21dbdb0-0x21dbfa1）
Inner_DestroyBlock    0x21d8c70（0x21d8c70-0x21d8e57）
Inner_DestroyBlockVec 0x21d8e60（0x21d8e60-0x21d904f）
Inner_MoveBlock       0x21db400（0x21db400-0x21db5d3）
Set*BlockSize* 分发器 0x21da030（0x21da030-0x21da95f，引用全部 Set* 名字）
```

`Inner_PlaceBlock(this, param2)` 包装层流程：
1. 上下文：`this+0x290 → [+0x2b8] → 虚表+0x60()` 得 16 位世界/区域 id
2. 取管理器全局：`call [0x34a5308]`
3. **核心调用** `0x21d4a60(mgr, out, &u16_id, param2)`（Vec 版核心 = `0x21d4e50`）
4. 成功后 `call 0x1431c30` 构造事件（名字 = 方法名字符串）→ `[0x34a52f8]` 发布
   —— 即 RTTI 观察到的 `BlockOptPlace` 通知的来源

## 5. 核心（0x21d4a60 / 0x21d4e50）→ StreamBuffer 操作对象

两者同构：
1. `call [0x34a54c8]` 取全局；读全局类型 id `[0x37b1824]`
2. 分配 0x80 字节（`[0x349f778]` allocator）→ `mov edx,2` 构造 → **vtable = 0x37b1e18（StreamBuffer）**
3. `0x21d6970(op, 2)` 初始化；`0x21d6a70(op, data)` 数据装载
4. `[0x34a5330](op, 0x21d5ac0(0)结果, param4)` 附加
5. **执行：`call [StreamBuffer_vtable + 0x70]`（槽 14）**，(op, param2, 0) → bool
6. 释放守卫，返回 bool

StreamBuffer 槽 14（libSandboxEngineDriver.dll 0x2e6e30）= 共享指针/引用计数管理层：
`[param2]` 为 shared_ptr 控制块（lock inc/dec @+0x20），数据体在 `[rax+0x30]`（指针）+ `[rax+0x38]`（长度）—— **真正的方块写入在更深层**。

StreamBuffer 方法簇位于 libSandboxEngineDriver.dll 0x2e6000~0x2e9500。

## 6. 运行时实例（真机 v2.7.2 已验证）

- BlockOperation 编辑态 2 个持久实例：0xe45d68a0 / 0xe45d6b20（跨扫描稳定）
- 实例 2 `+0x10` = 0xe4470370 = MainWorldProxy 内层世界核心

## 7. 阶段 2 结果（2027-01-01 运行时嗅探 + 虚调用面分析）

### 7.1 主虚表槽位修正（关键）

BlockOperation 主虚表 0x37b19a8 实际有 **139 槽**（此前 maxfuncs=80 读少了），
尾部槽位静态语义已确认（.rdata 直接引用，非 thunk）：

| 槽 | 偏移 [vt+8N] | 实现 | 语义 |
|---|---|---|---|
| 133 | +0x428 | 0x21dbbd0 | Inner_PlaceBlock |
| 134 | +0x430 | 0x21dbdb0 | **Inner_PlaceBlockVec（批量放置）** |
| 135 | +0x438 | 0x21d8c70 | Inner_DestroyBlock |
| 136 | +0x440 | 0x21d8e60 | Inner_DestroyBlockVec |
| 137 | +0x448 | 0x21db400 | Inner_MoveBlock |
| 138 | +0x450 | 0x21db5e0 | Inner_MoveBlockVec |

虚表结束于 0x37b1e00（其后 0x37b1e00=第二基类 COL、0x37b1e08=第二基类虚表、
0x37b1e10=StreamBuffer COL、0x37b1e18=StreamBuffer 虚表）。

### 7.2 实例拓扑修正

两个 /objects "实例"实为**同一对象的两个子对象**：
0xe45d6b20 = 0xe45d68a0 + 0x280（第二基类 subobject，vtable 0x37b1e08）。
直调目标实例 = **0xe45d68a0**（主虚表持有者，槽 133-138 可用）。

### 7.3 槽 134 直调签名（由调用方 0x1e8ca40 反汇编确认）

```
bool Inner_PlaceBlockVec(this, payload*)
  - payload 由 libEngine.dll ctor [IAT 0x349f740](rcx=&tmp, rdx=param2 或默认 0x34f5c03) 构造
  - 调用方链: caller this+0x148 → +0x1a8 → BlockOperation 对象
  - 核心 0x21d4e50: [0x34a5330](op, key=0x21d5ac0(0), payload) 附到 StreamBuffer op
  - StreamBuffer::execute 槽14(EngineDriver 0x2e6e30): 校验 [op+0x30](数据指针)/[op+0x38](长度)
    → 槽16(vtable+0x80, 0x2e91d0) 脏标记通知 → 更外层完成 chunk 应用
```

payload 疑似**序列化命令/字符串缓冲**（op+0x30/0x38 = ptr/len 结构，
与 ScriptBridge 内联字符串 "/templ..." 模式呼应），待运行时抓包确认。

### 7.4 运行时嗅探结果

- L0 Lua 写入（mw_block_place_blocks，3600 块 4s 完成）**不经过 BlockOperation/StreamBuffer**
  （在飞扫描 0 命中，实例快照放置前后零变化）——Lua 走的是另一条直写路径。
  含义：L1 直调要补的不是"Lua 能不能写"，而是**绕过 Lua 的引擎级批量入口**。
- 虚调用面：槽 133-138 在 .text 有 60+ 个调用函数（引擎高频 API），
  每个调用方都先经 `this+0x148 → +0x1a8` 链取 BlockOperation。

## 8. 阶段 3 路线

1. **payload 抓包（首选）**：槽 134 在调用方构造 payload 后立即调用——
   在 UI 真实放置时用 /probe 高频轮询 [0xe45d68a0+0x290]/世界核心附近的
   StreamBuffer 分配点，或直接逆 0x1e8ca40 的上游看 param2 来源。
2. **绕过层确认**：L0 Lua 快路径也值得逆向（setblock 的 Lua→C 绑定，
   libtolua.dll 导出），若 Lua 快路径本身支持批量，收益可能大于 StreamBuffer 链。
3. 槽 133/134 直调实验：/callv 槽模式 + 0xe45d68a0，payload 先用
   真机抓到的原样回放（幂等放置同坐标验证无副作用后再变异）。


## 附：产物

- `runtime/blockop_vt1_map.json` / `blockop_vt2_map.json` / `blockop_op_vt_map.json` — 槽位→真实实现映射
- `tools/thunk_map.py` — 混淆导入全链路解析（可复用于任意类）
- `tools/blockop_disasm.py` — 带间接跳转解析的虚表反汇编

## 9. 阶段 3 结果（buffer 路线评估 + 绕过 Lua 引擎入口打通）

### 9.1 结论：buffer 路线降级，Lua 绑定路线升为主线

运行时嗅探证明 L0 Lua 写入不走 BlockOperation/StreamBuffer；
跟踪 PlaceBlock 的真实调用链后确认：**Lua 快路径本身就是引擎直写**，
且绑定链全部可静态解析。BlockOperation/StreamBuffer 路线保留作引擎编辑器
事件面（BlockOptPlace 通知）参考，不再是写入主目标。

### 9.2 Lua → C 绑定链（完整解出）

```
Block.lua PlaceBlock(svc, blockid, x, y, z, face, color, worldId, btrigger)   [Lua 层校验/染色转换]
  → setBlockEx(world_userdata, blockid, x, y, z, face)          [C 闭包 0x16bede0]
    → 0x1bf5560(world_unwrapped, blockid, x, y, z, face)        [复合函数: 写入+Lua回调]
      → World 虚表槽 128 ([+0x400]): world→state 转换
      → **World 虚表槽 85 ([+0x2a8])**: 纯写入
      → OnCreate/Block.Add Lua 回调触发（字符串拼接 OnUse→_OnCreate）
```

- 全部 2007 个 Lua↔C 注册对已从巨型注册函数 0x16c63a0-0x16d6e53 恢复（明文名→C函数），
  **并已固化为可复用全表**：`runtime/lua_bindings.csv` / `.json` / `.md`
  （提取工具 `tools/extract_lua_bindings.py <game_dir>`，版本更新后可重跑；2027-01-01 落盘）。
  列：lua_name / kind（func=1241, var=703, const=63，按 libtolua 混淆导入名区分）/
  c_func_rva / call_import / tags / note。
  写入口候选：setBlockEx 0x16bede0 / setBlockAll A 0x16be4c0（内核=槽85）/
  setBlockAir / destroyBlock(Ex) / replaceBlock / setBlockData 等。
- 实参验证（debug hook 捕获）：PlaceBlock 传给 setBlockEx 的就是
  (world_userdata, 605, 9, 60, 8, 0)，blockid 无需预转换（605 与 GetBlockID 同空间）。

### 9.3 World 虚表槽 85 —— 纯写入原语（下一步直调目标）

```
bool World::slot85(WCoord* pos, int blockid, int state, int src)
  - pos    = &{int32 x, int32 y, int32 z}（栈上三连 dword）
  - blockid= 与 GetBlockID 同 id 空间（605 可直接用）
  - state  = slot128(world, blockid) 的返回值（r9d）
  - src    = 常量 3（来源枚举，脚本路径恒 3）
  - 批量形态：循环内 slot85(world, &pos2, blockid, state|8, 3)（多格方块 stamping）
```

调用方式：/callv **槽模式**（name=World&slot=85），实例归属护栏自动生效，
arg1 传坐标缓冲指针。所需 DLL 改动（v2.7.4 计划）：/callv 新增 `coord=X,Y,Z`
参数，在桥线程栈上构造 WCoord 并把指针作为 arg1 —— 无需引入任意内存写。

### 9.4 事故与教训（2027-01-01 崩溃 #2）

- 直接 /callv 调 0x1bf5560（传 World 实例指针）→ ret al=1 但无副作用（幂等无害）；
  传 Lua userdata 0x0205c44c20 → **游戏崩溃**。
- 根因：0x1bf5560 是「写入+Lua 回调」复合函数，尾部触发 OnCreate/Block.Add
  回调链，必须在 Lua VM 调用上下文内执行；桥 HTTP 线程直接调用缺 VM 上下文。
- **规则**：凡静态分析发现"函数内引用 lua51 导入或拼 Lua 回调名"的函数，
  禁止 /callv 直调，一律降级到其内部纯引擎函数（虚表槽模式）。
- userdata 地址不可作为 arg1 传给引擎函数：tolua userdata 首_qword 是
  World 指针（+0x00=0xe4458d50），引擎解包函数 0x2fa9e00 才做 unwrap。

### 9.5 v2.7.3 / v2.7.4 已落地（commit b06c96b / 待提交）

- /callv 支持 arg4/arg5（MS x64 栈参数），5 参引擎函数可调。
- 桥 DLL 重注入流程验证通过：launch_game(force=True) → helper 自动注入 →
  FGUI ui_act 点登录（simulateClick 绕 UIPI）→ mw_open_map 无 UI 开图 →
  方块读回 (8,60,8)=605 存档持久化成功。
- **v2.7.4**：/callv 新增 `coord=X,Y,Z`（桥线程栈上构造 `MWCoord3{int32 x,y,z}`，
  指针替代 arg1 传入，无任意内存写）；Python 层 callv/callv_slot 与 MCP 工具
  `mw_native_callv(_slot)` 透传 arg4/arg5/coord；Python 整数参数统一序列化为
  `0x..`（桥按 base-16 解析 arg*，十进制 605 曾被误读为 0x605=1541，已修正）。
- **真机闭环已验证**（2027-01-01，v2.7.4 pid 2760，World 实例 0xe45d4870 主虚表 130 槽）：
  `callv_slot(0xe45d4870, "World", 85, arg2=605, arg3=0, arg4=3, coord="10,60,8")`
  → ret=0x2fea4d01、46.6us；GetBlockID 读回 (10,60,8)=605（原为 0），
  幂等写 (8,60,8)=605 读回仍 605。slot128(world, blockid) 对 0/1/100/605/610/900 均返回 0。

### 9.6 v2.7.5 / v2.7.6 落地（C++ 批量端点 + 准入护栏 + 槽语义自愈）

- **v2.7.5 `POST /block_write`**：单次 HTTP 往返内在桥线程循环调用已解析的纯引擎槽
  `fn5(obj, &MWCoord3, blockid, state, src, 0)`，支持 `{x,y,z,blockid,state}` 与
  紧凑 `[x,y,z,blockid,state]` 两种 items 形态，上限 20000；独立 feature 开关 `block_write`；
  Python `native_bridge.block_write` + MCP 工具 `mw_native_block_write`（需 confirm=true）。
  - 真机实测（v2.7.6 pid 31484，World 0xe2fb1d60）：16 格 **82.9us（5.18us/格）**、
    256 格 **1000.9us（3.91us/格）**，逐格 `GetBlockID` 读回全 605；
    对比单格 /callv 46.6us/格，C++ 循环把格均开销压低约 10 倍。
- **v2.7.6 函数准入护栏（崩溃 #2 固化为代码）**：
  - `kVettedSlots` 白名单：`MainWorldProxy:25`、`World:85`、`World:128`；
    未验证槽默认拒绝 `slot_not_vetted`，可用 `/config {features:{callv_unvetted:true}}` 显式放开。
  - `kForbiddenRvas` 黑名单：`0x1bf5560`（Lua 复合函数），命中返回 `func_blacklisted`。
  - `GET /slot_policy` 自描述；`minworld_mcp/resources/slot_semantics.json` 知识库 +
    `minworld_mcp/slot_policy.py` 启动体检（核对白名单/黑名单/World 主虚表槽数 >=130，
    漂移时输出自愈命令）；MCP 工具 `mw_native_slot_policy`。
  - 真机实测：World 槽 0 → `slot_not_vetted`；base+0x1bf5560 → `func_blacklisted`；
    `slot_policy.check()` ok=true、World 130 槽、体检无 issue。
- **离线锚点**：`tools/exports_map.py` 产出 58 DLL / 116580 导出锚点快照（版本更新后 diff 导出名表）。
