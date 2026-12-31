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
