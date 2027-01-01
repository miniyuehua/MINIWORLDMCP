---
name: session_login_recover
tier: T0
trigger: mw_brief 显示 game.found=false / bridge.online=false / lua_state=false，或任何 T1 工具报 NATIVE_BRIDGE_UNAVAILABLE
tools: [mw_brief, mw_game_status, mw_game_launch, mw_open_map, mw_native_inject, mw_native_status]
---

# 前置证据

按 `mw_brief` 实际字段分流（禁止跳过取证直接拉起游戏）：

| 证据 | 处置 |
|---|---|
| `game.found=false` | 步骤 1（拉起） |
| `game.found=true` 但 `bridge.online=false` | 步骤 2（注入） |
| `bridge.online=true` 但业务仍失败 | 走 `ui_fallback_emergency` 配方 |

# 步骤

```python
# 1) 拉起启动链（严禁裸启 MiniGameApp.exe——会卡"更新出错 1225"）
mw_game_launch(launch_if_missing=True, timeout=120.0)

# 2) 桥未在线时注入（提权助手常驻自动注入，通常无需手动）
mw_native_inject()
mw_native_status()   # 确认 lua_state=true 且 lua_tid == hwnd_tid

# 3) 进图（一键引导：session_bootstrap 或 mw_open_map）
mw_open_map(worldid=<目标地图>)   # 或命令行 python -m minworld_mcp.session_bootstrap <worldid>
```

# 验证判据

- `mw_brief` 复查：`game.found=true`、`bridge.online=true`、`lua_tid==hwnd_tid`、`ui_timeouts=0`。
- 全程 45–60s 属正常；超过 2 分钟查 `game_status` 返回的窗口/弹窗字段。

# 回滚

- 卡 1225：确认是否误裸启 MiniGameApp.exe；关闭后从 MicroMiniNew.exe 启动链重来。

# next

- 回到原任务前重新读 `mw_brief`，用新证据确认状态恢复。
