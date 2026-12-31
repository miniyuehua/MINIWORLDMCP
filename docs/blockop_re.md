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
| VT1（主） | 0x37b19a8 | `.?AVBlockOperation@@` | 77/80 槽 → libSandboxEngineDriver.dll |
| VT2（附属） | 0x37b1e18 | `.?AVStreamBuffer@MNSandbox@@` | 18/20 槽 → libSandboxEngineDriver.dll |

注意：0x37b1e08/0x37b1e10 处是 COL 指针，StreamBuffer 真实虚表从 0x37b1e18 开始。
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

## 7. 阶段 2 路线（把静态 RE 换成运行时嗅探，性价比最高）

纯静态推进到"可直调"还需多层结构逆向（StreamBuffer 数据格式、shared_ptr 控制块、
param2 数据结构），建议改为**运行时辅助**：

1. **参数嗅探**：通过 `/probe` 快照 BlockOperation 实例 +0x290/+0x2b8 上下文；
   用 Lua 触发一次真实放置（L0 已通），前后 diff 世界核心内存，定位写入缓冲。
2. **槽位标定**：`/callv` 槽模式扫 BlockOperation VT1 无副作用槽（getter 类），
   配合 thunk_map 静态语义建立 `slot_semantics.json` 知识库初版。
3. **直调候选**：优先验证 StreamBuffer 槽 15（0x2e6010，`sub rsp,0x90` 重型函数）
   与槽 17（0x2e8cc0）——执行链的下一层。
4. MWP 槽 17-23（sar 4 分块坐标重型 API）重新纳入候选：可能与 Inner_* 同源。

## 附：产物

- `runtime/blockop_vt1_map.json` / `blockop_vt2_map.json` / `blockop_op_vt_map.json` — 槽位→真实实现映射
- `tools/thunk_map.py` — 混淆导入全链路解析（可复用于任意类）
- `tools/blockop_disasm.py` — 带间接跳转解析的虚表反汇编
