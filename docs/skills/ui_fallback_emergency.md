---
name: ui_fallback_emergency
tier: T2
trigger: T1 API 失效（返回 NATIVE_BRIDGE_UNAVAILABLE / ok=false）或等待超时；且 mw_brief 确认 bridge.online=true
tools: [mw_brief, mw_ui_tree_probe, mw_ui_fallback, mw_native_status]
---

# 前置证据（缺一不可）

1. T1 失败的**实际返回体**（error.code / fallback_reason），不是猜测的失效。
2. `mw_brief` → `bridge.online == true`（桥挂了 UI 也救不了，先走 session_login_recover）。
3. `mw_ui_tree_probe` 确认目标控件在 FGUI 树上（语义可达）。

# 步骤

```python
# 1) 只读探测（无需 confirm）
mw_ui_tree_probe(text="编辑地图")          # 返回 matched_count 与 rect/center

# 2) 门控执行（confirm=True + 非空 reason 引用证据）
mw_ui_fallback(
    steps=[{"action": "fgui_click", "text": "编辑地图"}],
    reason="mw_model_import 3 次 NATIVE_BRIDGE_UNAVAILABLE（见 mw_brief.audit），UI 探测确认 m2_btn_editMap 可达",
    confirm=True,
)
```

步骤 action：`fgui_click / fgui_wait / fgui_set / fill_file_dialog / click|key|hotkey`（Win32 显式兜底）。
语义选择器优先；盲坐标只允许作步骤内显式 `fallback` 块。

# 验证判据

- 返回 `ok=true` 且逐步 `success`；`mw_native_status` 复查 `ui_timeouts` 未增长。

# 回滚 / 纪律

- 应急完成后**尽快回到纯 API 主链**；严禁把 T2 当主链复用。
- 版本更新后按钮失效 → 按 `docs/version_rebase_playbook.md` §10 重校准语义选择器。

# next

- T2 也失败且证据充分 → `deep_native_debug` 配方（T3）。
