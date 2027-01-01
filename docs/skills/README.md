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

**Plan IR 执行引擎（mw_plan，P2/D0 落地，llama.cpp 模式映射）**：云端大模型=编译前端（唯一语义来源，MCP 内零自然语言），mw_plan=推理引擎（封闭词表校验/批量合并吃掉 334×往返税/成本干跑/后端调度/幂等重放），算子多后端层=Vulkan 类比（每 op 多后端，route_learner 经验选路，不可用后端如实登记原因）。蒸馏三铁律（2027-01-02 定案）：①API 事实进 OP_SPECS 注册表不进神经网络权重（版本更新时注册表随 version_rebase 走，组合知识存活）②数值不由网络生成——网络产 op 骨架+槽位，确定性代码填数③运行环境特异性靠封闭词表+注册表校验强制（未知 op loudly 拒绝），不靠权重。学生网络输入=结构化任务描述符（枚举+参数槽），输出=op 词表序列（D0 数据集：tools/gen_plan_dataset.py → runtime/training/plans_dataset.jsonl）。

**学习型路由（route_learner.py，闭环 L3/L4 的第一块实体）**：每次工具调用自动写入经验账本 `runtime/routing_experience.jsonl`（intent/路线/成败/耗时/批量特征）。三段学习阶梯：冷启动（<3 样本）回落静态路由表 → Beta(1,1) 频带臂（UCB1 探索红利）→ ≥50 样本启用线性上下文模型（纯 python logistic，特征 [1, log1p(n_items), bridge_online]）。`mw_brief.routing.suggestions` 输出存在真实分叉 intent 的已证实路线；子 intent（`block_write.bulk`）样本不足自动递归上卷父 intent。子神经网络（numpy MLP）升级路径留待账本数千样本后——冷启动上神经网络是过拟合制造机。路由推理是微秒级任务，禁止为此引入 GPU/Vulkan/网络推理。

**b 路线（运行时工具面管理）**：轻任务用 `mw_toolset(action="apply", profile="compact")` 把暴露面裁到 18 个工具并压缩描述（实测省 83% 描述 token），完成大任务后切回 `full`；`build`（建图全集）/`debug`（排错全集，含 T2/T3）两档按需。`mw_toolset` 与 `mw_brief` 任何档位常驻。

## 路由表（MoE Router 静态化；三维判据：性能强度 × 危险度 × 版本抗性）

> 决定变量是**往返次数**，不是执行层语言。真机实测（2027-01-01，桥 v2.7.7）：
> 单次 HTTP 往返 **11.2ms**；C++ 槽 85 批量写 1000 块 **31ms**（31µs/格，桥内执行 21.6ms）；
> 同能力单发逐块 **10.4ms/块**（外推 1000 块 = 10.4s，**比批量慢 334 倍**）；
> LuaJIT 纯执行 1M 次 table 写 **22ns/op**——执行层几乎免费，成本全在传输。

| 任务类型 | 路由到 | 依据 | 危险度/版本抗性 |
|---|---|---|---|
| 大批量高频写（≥100 格/次） | `mw_native_block_write`（C++ 槽 85，**必须批量**） | 实测 334× 差距 | 中/高（槽位有护栏+离线审定） |
| 零散单块读写 | `mw_block_place_blocks` / `mw_block_get` | 往返一次即可 | 低/高 |
| 胶水/探索/参数未定 | Lua（`mw_lua_exec` + session/batch） | 执行层 22ns/op，安全可试错 | 低/高（tolua 注册表抗漂移） |
| 多步 Lua 逻辑 | `mw_native_session`/`mw_native_batch`（一次往返跑多段） | 往返是主要成本 | 低/高 |
| 官方编辑器能力 | `mw_official_tool`（7801 直调） | 免 7800 重复通道 | 低/中 |
| 界面卡点（API 失效/超时） | T2 `mw_ui_fallback`（先 `mw_ui_tree_probe`） | 语义可达性证据 | 中/低（UI 随版本漂） |
| 未封装原生能力 | T3 `mw_native_callv`/`mw_native_probe` | 仅排错/逆向验证 | 高/中（须离线审定） |

**反塌缩自检**：`mw_brief` 的 `routing` 节统计最近工具调用分布，出现以下信号即视为路由退化——
① 同一工具连续调用 >15 次（应批量/换通道）；② 大批量写操作仍走 Lua 循环逐次往返；
③ T3 使用频次异常上升。路由决策遵循「证据先行」纪律：升级前先取 `mw_brief` 证据。

**T3 存在的意义**：让 AI 知道深层能力存在（调试、逆向验证、未封装能力的临时通道），但绝不轻易使用——
它不是 T1 的替代品。每次 T3 调用都带 `via="deep_native"` 标签与 `reason` 留痕，事后可审计。

## D1 蒸馏学生：plan 提案者（2027-01-02）

**分工**：训练侧 torch/CUDA（`tools/train_plan_proposer.py`，34.4 万参数 seq2seq，val 精确匹配 1.000）→ 导出 `plan_student.npz`；服务侧 `minworld_mcp/plan_student.py` 纯 numpy 前向（零 torch，微秒级）→ `mw_plan_student` 工具。

**链路**：结构化任务描述符（封闭词表 5 任务类型 + params 数值槽，零自然语言）→ 学生产 op 骨架（26 token 词表）→ 确定性组合引擎填数值槽（`compose_plan`：壳体拓扑/包围盒/pillar 按序偏移）→ `validate_ops` + `dry_run` → **提案绝不执行**，云端确认后交 `mw_plan(execute, confirm=True)`。

**门控与回流**：`mode=feedback` 把云端确认结果（accepted 显式必填）写 `runtime/student_feedback.jsonl`——**提案接受率是真指标**；被接受提案回流为下一轮训练数据。训练分布外任务 loudly 拒绝，绝不静默编造。

**真机基准**：propose 18.7ms（首推含权重懒加载；稳态 ~4ms）vs 云端大模型生成 plan 的秒级往返；真机端到端 wall 4×2 执行 8/8 回读匹配、清理 8/8 空。

**三铁律**（继承 D0）：①API 事实在 `plans.OP_SPECS` 注册表（version_rebase 跟随），不进权重 ②数值由代码填槽，网络只产骨架 ③封闭词表强制（未知 op/id loudly 拒绝），不靠权重记忆。

## D2 修订版：级联路由 + 反馈 schema v2（2027-01-02，方法论 arXiv:2612.45373）

**来源**：Hua & Artzi (Cornell) *Trading Off Autonomy and Learning with Adaptive LLM Cascades*——LinUCB 路由器 + 单一 τ 旋钮 + 探索加权修正 + 教师调用即蒸馏示范。四条移植映射见会话记录；此处只记落地语义。

**级联路由（route_learner.cascade_*）**：决策层 intent `student_first vs teacher_direct`，LinUCB（7 维任务特征 [1, 任务类型 one-hot×5, log1p(规模)]，纯 python Gauss-Jordan 逆，状态持久化 `runtime/cascade_router.json`）。**探索加权修正**：探索红利只给 teacher_direct 臂（其奖励可观察——教师被调用即产出 plan，agr 可精确计算）；student_first 红利恒 0。冷启动教师臂 bonus=α 天然先探索教师。`mw_plan_student(propose)` 响应带 `router` 建议；`mw_brief.routing.cascade` 报告臂计数。

**反馈 schema v2（plan_student.record_feedback）**：两阶段（①决策 accepted(+teacher_plan) ②验证 verified 二次调用，自动从 `runtime/student_proposals.jsonl` 登记合并）。奖励表：
- student_first：verified=True→+1.0 / False→-1.0 / None→0.0（真值增强：论文此臂恒 0，我们有 verify_blocks 回读）
- teacher_direct：agr=True（教师产出与学生哈希一致=多余调用）→-1.0；agr=False & verified=False（教师产出回读失败）→-1.0；否则→+(1-τ)/τ（τ 默认 0.5，语义=跳过教师出错概率上界）
- agr = plan 规范化哈希精确比对（封闭词表 IR 免费精确 comparator，优于论文 NL 比对）
奖励实时喂 cascade LinUCB；路由器故障绝不阻塞业务回流。

**真机闭环**：propose（router 冷启动 teacher_direct）→ platform 3×3 execute → 回读 9/9 → 两阶段反馈 0→+1.0 → cascade 收回流 → 清理 0 失配。

## D2 ③④：replay buffer + 流族评测（2027-01-02）

**③ 蒸馏 replay buffer（`minworld_mcp/replay.py`）**：有用的教师修订 / 真值验证通过的学生提案回流为训练金标（plan 必先过封闭词表 validate_ops，坏数据 loudly 拒绝）。`RETRIGGER_N=20` 每满 N 条给 `retrain_hint`（离线重训命令）；**MCP 进程零 torch**——重训 job 在训练 venv 跑 `tools/train_plan_proposer.py --replay`（replay:base ≤ 0.5 混合回放防遗忘，npz 原子替换 + 金标回归冒烟）。`verified=None` 的数据不经环境终审，绝不入 buffer。

**④ 流族评测（`tools/eval_cascade_stream.py`）**：S1 均匀 / S2 abrupt swap（版本更新类比）/ S3 incremental（新模板逐步引入类比）；驱动**真实** cascade LinUCB 与奖励表，学生/教师用概率模拟器；扫 (α, τ) 输出 (teacher_call_rate, agreement) Pareto → `runtime/eval/cascade_pareto.json`。已观测：S2 中 α=0.3 以 41% 教师调用率把 agreement 0.75→0.95；小 α 塌缩回纯学生——**已接入**：`version_rebase` verdict≠no_module_change 时自动调 `route_learner.cascade_decay(0.3, 2.0)`（A/b 缩放→教师臂红利自动回升 + α×2 封顶 0.6；例行同版本重算不触发）；实测 α=0.05+decay@swap 教师调用率 0.005→0.175（35×）、agreement +5pp。

## 语义面扩展 v2：8 类任务 + 形状化验证（2027-01-02，EV-SEM-V2）

**词表**：任务类型 5→8（+box_fill/tower/stair_row），id 词表 10→13（+box/tower/step），token 26→29，级联特征 7→10 维；数据集 480 样本；重训 59.5s val_exact=1.000。级联维度漂移自动遗忘（select 检测陈旧维度臂 → A/b 丢弃 + vocab_drift 事件，教师臂回冷启动探索）。

**形状化验证（重要修复）**：`verify_blocks` 新增可选 `allow_empty`+`expect_count`——bbox 内空格合法、只查占格异料、全量覆盖时精确校验占格数。旧实心语义对阶梯/柱阵会把合法空格判成失配（真机 stair_row 写入全成功却被判 9 失配、级联收假 -1.0）。rate 体积感知：≤512 全量精确，>512 抽样查异料。柱阵/阶梯一律走 shaped 语义。

**幂等重放注意**：完全相同的清理计划 plan_id 相同会被重放跳过——重复清理用差异化 op。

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
