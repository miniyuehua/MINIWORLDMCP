---
name: deep_native_debug
tier: T3
trigger: T1 + T2 均失败且证据充分；需要直调虚表槽 / callv / 内存探测做排错或验证未封装能力
tools: [mw_brief, mw_native_callv, mw_native_probe, mw_native_slot_policy, mw_native_rtti]
---

# 准入门槛（不满足禁止进入本层）

1. **T1 与 T2 的失败证据链完整**：保留每次失败返回体（error.code、fallback_reason）与
   `mw_brief.audit.failed_recent` 记录。
2. **离线证据**：目标函数/槽位的语义已经 `tools/vtable_disasm.py` 离线审定
   （参数栈位、寄存器约定、返回语义），并已登记进 `docs/function_links_registry.md`。
3. **历史红线**：严禁盲调未确认签名方法（崩溃 #2 教训）、严禁在游戏进程 FFI 调
   `luaL_newstate/luaL_openlibs`、严禁加载 `.assetpacket`。

# 步骤（从只读到调用，逐级取证）

```python
# 1) 只读内存探测（先取地址证据，不改任何状态）
mw_native_probe(kind="objects", rtti_name="World", reason="T1 block 工具失败于 X；需定位活实例地址", confirm=True)
mw_native_probe(kind="probe", addr="0x...", reason="验证 vtable 指针与 vtable_disasm 推断一致", confirm=True)

# 2) 直调（槽形式优先：活虚表+RTTI 校验解析地址，不手搓）
mw_native_callv(obj="0x...", name="World", slot=25,
                reason="mw_brief 显示 World 查询 API 均失败；槽 25 已离线审定(mov rax,[rcx+8];ret)", confirm=True)

# 3) 副作用复核
mw_native_probe(kind="logs", reason="复核 callv 是否产生预期桥日志", confirm=True)
```

# 验证判据

- 返回 `rax` 与 `elapsed_us`；`form=slot` 时 obj 已过 RTTI instance-of 校验。
- 调用后 `mw_game_state` / `mw_brief` 复核世界状态无异常。

# 回滚 / 纪律

- 任何异常行为立即停止 T3，重启走 `session_login_recover`。
- T3 是一次性逃生舱：验证成功后把结论提炼为 T1 工具或登记进函数联系表，**禁止把 T3 当主链复用**。

# next

- 新函数联系当轮登记 `docs/function_links_registry.md`；语义稳定后提议封装为 T1 工具。
