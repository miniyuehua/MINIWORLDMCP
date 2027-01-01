# 技能配方库（类 Skill 架构）与分层工具模型

> 本目录是 AI 的「决策依据 + 操作配方」层。每个配方按 SKILL.md 写法组织：
> **触发条件 / 前置证据 / 步骤 / 验证判据 / 回滚 / next**。
> AI 只在命中触发条件时读取对应文件（渐进披露，省 token）。

## 核心纪律：证据先行（Evidence Before Decisions）

1. **任何决策前必须有实际证据**——先调 `mw_brief`（一次调用聚合桥健康/游戏状态/路线C台账/资产/最近失败审计/技能索引），
   或读取对应状态工具的真实返回值。禁止凭推测、记忆或"应该是"跳层。
2. **层级升级必须逐级**：T0 → T1 → T2 → T3。每次升级在门控工具的 `reason` 中**引用证据字段**
   （例：`reason="mw_brief.audit.failed_recent 显示 mw_model_import 连续 3 次 NATIVE_BRIDGE_UNAVAILABLE"`）。
3. **失败先取证再重试**：工具失败时先看返回体的 `error.code` 与 `fallback_reason`，必要时查
   `mw_mcp_audit_log` 与桥日志，而不是盲目重复同一调用。
4. **经验沉淀**：成功的多步序列若可复用，按本目录格式提炼为新配方并登记进 `index.json`。

## 分层模型（Tier）

| 层级 | 定位 | 工具 | 门控 |
|---|---|---|---|
| **T0 观测** | 只读，决策证据来源 | `mw_brief`、`mw_ping`、`mw_game_status`、`mw_native_status`、`mw_game_state`、`mw_ui_screenshot`、`mw_mcp_audit_log` | 无 |
| **T1 主链 API** | 默认所有业务 | 方块（`mw_block_*`/`mw_native_block_write`/`mw_scene_commit`）、模型（`mw_model_import` 等）、Lua（`mw_lua_exec(confirm=true)`）、会话地图、`mw_official_tool` | 业务性 confirm |
| **T2 应急 UI 备选** | 仅 T1 失效/超时后 | `mw_ui_tree_probe`（只读探测）、`mw_ui_fallback` | `confirm=True` + 非空 `reason`；`MW_UI_FALLBACK=0` 可停用 |
| **T3 深层原生** | 仅 T1+T2 均无法达成 | `mw_native_callv`、`mw_native_probe` | `confirm=True` + 非空 `reason`（必须引用证据）；`MW_DEEP_NATIVE=0` 可停用 |
| **T3-offline 离线重算** | 版本更新后 | `python tools/version_rebase.py`、`tools/vtable_disasm.py`、`tools/extract_lua_bindings.py` | 不碰游戏进程，无需门控 |

**b 路线（运行时工具面管理）**：轻任务用 `mw_toolset(action="apply", profile="compact")` 把暴露面裁到 18 个工具并压缩描述（实测省 83% 描述 token），完成大任务后切回 `full`；`build`（建图全集）/`debug`（排错全集，含 T2/T3）两档按需。`mw_toolset` 与 `mw_brief` 任何档位常驻。

**T3 存在的意义**：让 AI 知道深层能力存在（调试、逆向验证、未封装能力的临时通道），但绝不轻易使用——
它不是 T1 的替代品。每次 T3 调用都带 `via="deep_native"` 标签与 `reason` 留痕，事后可审计。

## 配方索引

机器可读版：`index.json`（`mw_brief` 的 skills 节直接读取此文件）。

| 配方 | 层级 | 触发 |
|---|---|---|
| [route_c_model_import.md](route_c_model_import.md) | T1 | 导入 .obj/.glb 模型到当前世界 |
| [scene_commit.md](scene_commit.md) | T1 | 一次性提交方块地形+模型+传送 |
| [session_login_recover.md](session_login_recover.md) | T0→T1 | 游戏未启动/未登录/桥未注入 |
| [ui_fallback_emergency.md](ui_fallback_emergency.md) | T2 | T1 API 失效（NATIVE_BRIDGE_UNAVAILABLE）或超时 |
| [deep_native_debug.md](deep_native_debug.md) | T3 | T1+T2 均失败，需直调虚表槽/内存探测排错 |
| [version_rebase_offline.md](version_rebase_offline.md) | T3-offline | 游戏版本更新，绑定/槽位/密码需重算 |

## 新配方模板

```markdown
---
name: <配方名>
tier: T1
trigger: <何时读这个文件>
tools: [<涉及的 MCP 工具>]
---
# 前置证据
# 步骤（精确工具调用序列，含 confirm 旗标与示例参数）
# 验证判据（如何确认成功，防兜底）
# 回滚（失败时如何恢复）
# next
```
