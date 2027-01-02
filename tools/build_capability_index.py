#!/usr/bin/env python3
"""build_capability_index.py — 一键生成任务进度与工具/资产索引（Markdown + 机器可读 JSON）。

为什么做成生成器：手工维护工具索引表必然随代码修改而失真。本脚本直接从
`minworld_mcp/server.py` 用 AST 提取所有 `@mcp.tool` 函数的精确参数签名，与内置
`TOOL_META`（用途/分组/示例元数据）做严格集合比对后同时生成：
  - `docs/capability_index.md`（人读：进度快照 + 42 工具索引（分层） + Python API + 离线工具 + 资产路径表）
  - `runtime/capability_index.json`（机器读：供 agent 直接读取工具签名与文件路径）
单测 `tests/test_capability_index.py` 强制磁盘文件与生成结果一致，防止索引过期。

用法（纯 stdlib，任意 Python 3.10+ 均可运行，无需 capstone / pywin32）：
  python tools/build_capability_index.py          # 重新生成两份文件
  python tools/build_capability_index.py --check  # 只校验是否最新（不一致退出码 1）
"""
from __future__ import annotations

import argparse
import ast
import json
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "minworld_mcp" / "server.py"
MD_PATH = REPO_ROOT / "docs" / "capability_index.md"
JSON_PATH = REPO_ROOT / "runtime" / "capability_index.json"

# (group, summary, confirm_required, example)
TOOL_META = {
    # 1. Lua 与原生桥核心（9）
    "mw_ping": ("Lua 与原生桥核心", "测原生桥 Lua 连通性；离线返回结构化 offline + NATIVE_BRIDGE_UNAVAILABLE 指引", False, '{"action": "ping"}'),
    "mw_lua_exec": ("Lua 与原生桥核心", "【唯一通用 Lua 入口】7801 原生桥同步执行 Lua 并回读结构化 results；支持 session 持久会话；绝不回退 7800 盲发", True,
                    'mw_lua_exec(code="return 1+1", confirm=True)'),
    "mw_native_session": ("Lua 与原生桥核心", "持久命名会话 REPL（默认 session='repl'，变量跨调用保留且不污染 _G）", True,
                          'mw_native_session(code="x = 42; return x", session="myjob", confirm=True)'),
    "mw_native_batch": ("Lua 与原生桥核心", "一次 HTTP 往返批量执行多段 Lua（codes 数组），减少 IPC 开销", True,
                        'mw_native_batch(codes=["return 1", "return 2"], confirm=True)'),
    "mw_native_wait": ("Lua 与原生桥核心", "在桥内按 interval_ms 轮询一段 Lua 条件直到为真或超时（替代 Python sleep 轮询）", True,
                       'mw_native_wait(code="return isInMap and true or false", timeout_ms=8000, confirm=True)'),
    "mw_native_status": ("Lua 与原生桥核心", "桥完整状态：助手 running、端口可达、lua_state、version、lua_tid/hwnd_tid、ui_timeouts、能力位", False, '{}'),
    "mw_native_inject": ("Lua 与原生桥核心", "强制注入随包 mw_bridge.dll 并等端口与 lua_State 就绪（通常自动注入即可）", False, 'mw_native_inject()'),
    "mw_native_config": ("Lua 与原生桥核心", "查看/修改桥运行时功能开关（lua/callv/block_write 等白名单 feature）", False, 'mw_native_config(action="get")'),
    "mw_native_rtti": ("Lua 与原生桥核心", "按类名查 MSVC RTTI 与虚表地址/槽数（槽位版本自检用，如 name='World'）", False, 'mw_native_rtti(name="World")'),

    # 2. 槽位护栏与方块建造（7）
    "mw_block_place_blocks": ("槽位护栏与方块建造", "纯 API 放置/替换方块（支持逐格或 box 范围；verify=True 默认读回验证）", False,
                              'mw_block_place_blocks(box={"x0":10,"x1":12,"y0":60,"y1":60,"z0":10,"z1":12}, blockid=605, mode="place")'),
    "mw_block_get": ("槽位护栏与方块建造", "读取指定坐标方块 blockid/dir/data（纯 API 回读）", False, 'mw_block_get(x=10, y=60, z=10)'),
    "mw_block_remove_blocks": ("槽位护栏与方块建造", "移除方块并默认回读验证为空气", True, 'mw_block_remove_blocks(blocks=[[10,60,10]], confirm=True)'),
    "mw_native_block_write": ("槽位护栏与方块建造", "【C++ 批量写块】World 槽 85 高速写入（约 3.9us/格，受 slot_policy 白名单护栏保护；items 支持 [x,y,z,bid,state]）", True,
                              'mw_native_block_write(obj="<World对象地址，可由mw_scene_commit自动解析>", items=[[10,60,10,605,0]], confirm=True)'),
    "mw_native_slot_policy": ("槽位护栏与方块建造", "查询槽位准入白名单/黑名单与 slot_semantics.json 一致性体检", False, 'mw_native_slot_policy()'),
    "mw_job_status": ("槽位护栏与方块建造", "查询异步批量方块任务进度（大批量 place_blocks 返回 job_id 时用）", False, 'mw_job_status(job_id="<job_id>")'),
    "mw_scene_commit": ("槽位护栏与方块建造", "声明式一次提交：批量写块（自动解析并缓存 World 句柄）+ 多个路线 C 模型挂载 + 可选传送", True,
                        'mw_scene_commit(box={"x0":1,"x1":3,"y0":60,"y1":60,"z0":1,"z1":3}, models=[{"input_path":"D:/assets/crate.obj"}], confirm=True)'),

    # 3. 模型：路线 C 纯 API（5）
    "mw_model_import": ("模型（路线 C 纯 API）", "【唯一默认模型导入入口】.obj/.glb → body.obj+body.png 加密包 → 本地零上传注册 → 几何验证挂载（防默认兜底误判）；带内容哈希缓存快路径，零 UI 零云", False,
                        'mw_model_import(input_path="D:/assets/crate.obj", name="木箱")'),
    "mw_model_set": ("模型（路线 C 纯 API）", "把已知 model_str / asset_id 直接挂载到目标（不改地图资源表）", False,
                     'mw_model_set(model="skin_259", target="host_player")'),
    "mw_model_recover": ("模型（路线 C 纯 API）", "恢复目标默认/原皮肤模型（宿主异常兜底恢复）", False, 'mw_model_recover(target="host_player", confirm=True)'),
    "mw_model_local_remove": ("模型（路线 C 纯 API）", "安全移除本地模型资源（RemoveResourceInfo+Save；拒绝删 serverId 非空的云端资源；残留文件移隔离区）", True,
                              'mw_model_local_remove(logic_id="s_123456_1", confirm=True)'),
    "mw_asset_registry": ("模型（路线 C 纯 API）", "查询内容哈希资产登记表（源文件 sha256 → 已验证 model_str / asset_id）", False, 'mw_asset_registry()'),

    # 4. 会话·地图·生物（8）
    "mw_game_status": ("会话·地图·生物", "游戏窗口/进程与原生桥就绪综合状态", False, 'mw_game_status()'),
    "mw_game_launch": ("会话·地图·生物", "拉起游戏进程并等待窗口/桥就绪（登录进图推荐直接用 session_bootstrap.py，见下）", False, 'mw_game_launch(timeout=120)'),
    "mw_local_maps": ("会话·地图·生物", "列出本地存档地图（支持 name_contains 过滤，拿 worldid）", False, 'mw_local_maps(name_contains="测试")'),
    "mw_open_map": ("会话·地图·生物", "按 worldid / index / 名称打开地图进入 UGC 编辑态（纯 API 请求进图）", True, 'mw_open_map(worldid=31024076992189, confirm=True)'),
    "mw_game_state": ("会话·地图·生物", "当前游戏状态快照（界面/地图/玩家摘要）", False, 'mw_game_state()'),
    "mw_route_exec": ("路由执行通道", "L1 程序快路径：意图标签→master asset table 配方→version_probe→precondition 校验→执行→postcondition 断言；非 completed 必带 escalate 分级（capability_gap/version_drift/precondition_failed/confirm_required），LLM 只读 status+escalate 决策", True, 'mw_route_exec(intent="map_create,model_insert", params_json="{\\"world_type\\":1,\\"model_path\\":\\"...\\",\\"name\\":\\"ai_canvas\\"}", confirm=True)'),
    "mw_player_get_pos": ("会话·地图·生物", "获取玩家坐标（默认 host_player 宿主）", False, 'mw_player_get_pos()'),
    "mw_player_teleport": ("会话·地图·生物", "传送玩家到 (x,y,z)（纯 API Actor/Player 调用）", False, 'mw_player_teleport(x=100, y=70, z=100)'),
    "mw_spawn_prefab": ("会话·地图·生物", "在指定世界坐标生成生物/预制体（支持 prefab_id 或 asset_id）", False,
                        'mw_spawn_prefab(prefab_id="<prefab_id>", x=100, y=65, z=100)'),

    # 5. 官方能力与探查（4）
    "mw_official_tool": ("官方能力与探查", "【官方能力统一入口】7801 原生桥直调游戏内官方 Lua 工具模块 luascript.ugc.mcp.tools.*（替代已删的 7800 HTTP 三套客户端）", False,
                         'mw_official_tool(module="luascript.ugc.mcp.tools.ResourceAssetTools", tool_name="...", args={})'),
    "mw_probe_environment": ("官方能力与探查", "探测当前 Lua 沙盒环境与服务可用性（纯原生桥只读）", False, 'mw_probe_environment()'),
    "mw_probe_lua_import_bindings": ("官方能力与探查", "探测 Lua 导入绑定可用性（辅助版本升级后核对模块路径）", False, 'mw_probe_lua_import_bindings()'),
    "mw_notify": ("官方能力与探查", "向游戏发送通知/提示消息（纯 API）", False, 'mw_notify(msg="建造完成")'),

    # 6. 观察与配置审计（4）
    "mw_ui_screenshot": ("观察与配置审计", "被动截取游戏客户区 PNG（只读观察，不含点击驱动）", False, 'mw_ui_screenshot(scope="client")'),
    "mw_mcp_audit_log": ("观察与配置审计", "查询 MCP 工具调用审计日志（最近 N 条、可按 tool 过滤失败项）", False, 'mw_mcp_audit_log(limit=20, only_failed=True)'),
    "mw_get_config": ("观察与配置审计", "读取当前 MCP 配置（路径、超时、护栏等）", False, 'mw_get_config()'),
    "mw_update_config": ("观察与配置审计", "更新白名单内的配置项（非法键会被拒绝）", False, 'mw_update_config(updates={"poll_interval": 0.3})'),
    # 7. 应急 UI 备选（FGUI 通道；仅 API 失效/超时后使用，强制门控）
    "mw_ui_tree_probe": ("应急 UI 备选（FGUI 通道）", "【应急备选·只读诊断】API 失效/超时前探测 FGUI 树：按 text/name/cls/path 语义查找控件（不点击）；mark=True 附 Set-of-Mark 编号标注截图", False,
                        'mw_ui_tree_probe(text="导入本地资源")'),
    "mw_ui_fallback": ("应急 UI 备选（FGUI 通道）", "【应急备选·写操作】API 完全失效或超时后执行标定 FGUI 语义步骤（fgui_click/fgui_wait/fgui_set/fill_file_dialog/Win32 显式兜底）；强制 confirm=True + 非空 reason 审计；MW_UI_FALLBACK=0 全局停用", True,
                      'mw_ui_fallback(steps=[{"action": "fgui_click", "text": "确定"}], reason="纯API导入超时", confirm=True)'),
    # 8. T0 决策证据包 + T3 深层原生逃生舱（分层模型见 docs/skills/README.md）
    "mw_brief": ("T0 决策证据包", "【决策前必读】一次调用聚合全部只读态势证据：桥健康、游戏状态、路线C台账(未决义务/证据)、资产登记、最近失败审计、技能索引与分层升级规则；升级层级前必须先取本证据", False,
                 "mw_brief()"),
    "mw_native_callv": ("T3 深层原生逃生舱", "【终极逃生舱】直调虚表槽(slot 形式优先，活虚表+RTTI 校验)或原生函数(func 须在游戏模块镜像内)；强制 confirm=True + 非空 reason 引用证据；严禁盲调未审定槽位；MW_DEEP_NATIVE=0 可停用", True,
                        'mw_native_callv(obj="0x...", name="World", slot=25, reason="T1/T2 失败证据...", confirm=True)'),
    "mw_native_probe": ("T3 深层原生逃生舱", "【深层只读诊断】kind=probe 任意内存读取(hex/qwords/module_rva)；kind=objects RTTI 堆扫存活实例；kind=logs 桥操作日志环；强制 confirm=True + 非空 reason", True,
                        'mw_native_probe(kind="probe", addr="0x...", reason="验证 vtable 与离线推断一致", confirm=True)'),
    # 9. b 路线：运行时工具面管理
    "mw_toolset": ("运行时工具面管理", "【b 路线】按任务强度动态增删暴露的 MCP 工具：action=current/profiles/apply，profile=full/compact/build/debug；compact 档描述压缩省 token；mw_toolset 与 mw_brief 任何档位常驻；客户端下次 tools/list 可见变更", False,
                   'mw_toolset(action="apply", profile="compact")'),
    # 10. Plan IR 执行引擎（P2/D0）
    "mw_plan": ("Plan 引擎（T1 主链）", "【Plan IR 执行引擎】声明式操作计划：mode=validate 封闭词表+参数校验 / dry_run 批量合并+后端调度+成本估算报告 / execute 幂等执行（写操作需 confirm=True，失败即停断点重放）；封闭词表由注册表强制，未知 op loudly 拒绝；API 事实进注册表（version_rebase 跟随更新），蒸馏学生网络只学组合", True,
                'mw_plan(ops=[{"op": "block_fill", "origin": [10000, 20, 10000], "dims": [32, 1, 32], "blockid": 410}], mode="dry_run")'),
    # 11. D1 蒸馏学生 plan 提案者
    "mw_plan_student": ("蒸馏学生提案者（D1+D2 级联）", "【plan 提案者+级联路由】纯 numpy 小网络（约 34 万参数，训练侧 torch/CUDA tools/train_plan_proposer.py，服务侧零 torch）：mode=propose 结构化任务描述符（封闭词表 8 任务类型 + params 数值槽，零自然语言）→ op 骨架 → 确定性组合引擎填槽 → validate+dry_run + router 建议（LinUCB 级联：student_first=信任草案/teacher_direct=先云端修订）；mode=feedback 两阶段回流——①决策：accepted + teacher_plan（agr=plan 哈希精确比对，一致=多余调用 reward-1，不同=有用 +（1-τ)/τ）②验证：执行回读后 verified 二次调用（student_first verified=True→+1/False→-1，真值来自 verify_blocks）；奖励实时喂 cascade LinUCB（探索红利仅 teacher_direct，arXiv:2612.45373）；mode=exemplars（教师 few-shot 范例：replay 真值+缓存骨架）/stats/info。提案绝不执行——确认后交 mw_plan(execute, confirm=True)", False,
                        'mw_plan_student(task_type="wall", params={"origin": [3, 7, 3], "axis": "x", "length": 4, "height": 2, "thickness": 1, "blockid": 410})'),
    "mw_session_bootstrap": ("一键会话恢复（崩溃恢复链）", "【崩溃/重启后单命令恢复】拉起游戏(MicroMiniNew)→注入原生桥→API 登录（无 UI 点击，按钮就绪即 Lua API 点击，限 2 次）→API 进图编辑态。硬超时 150/60/60s，五类结构化错误返回决策层（LAUNCH_TIMEOUT/BRIDGE_NOT_READY/LOGIN_TIMEOUT/MAP_ENTER_TIMEOUT/UI_THREAD_BLOCKED），phases 带各阶段耗时。幂等：已在目标地图编辑态时 already_in_map 跳过。需 confirm=true；前置=注入助手已运行（runtime/tools/start_native_bridge_admin.bat，一次 UAC 人工确认）", True,
                        'mw_session_bootstrap(world_id=31024076992189, confirm=True)'),
}

# 分层标签：T0 观测 / T1 主链 / T2 应急 UI / T3 深层原生 / T3-offline 离线重算
TOOL_TIERS = {
    "mw_brief": "T0", "mw_ping": "T0", "mw_game_status": "T0", "mw_game_state": "T0", "mw_session_bootstrap": "T0",
    "mw_native_status": "T0", "mw_native_rtti": "T0", "mw_native_slot_policy": "T0",
    "mw_native_config": "T0", "mw_get_config": "T0", "mw_mcp_audit_log": "T0",
    "mw_local_maps": "T0", "mw_asset_registry": "T0", "mw_ui_screenshot": "T0",
    "mw_route_exec": "T1",
    "mw_ui_tree_probe": "T0",
    "mw_ui_fallback": "T2",
    "mw_native_callv": "T3", "mw_native_probe": "T3",
    "mw_toolset": "T0", "mw_plan": "T1", "mw_plan_student": "T1",
}

PYTHON_APIS = [
    {"module": "minworld_mcp.native_bridge", "func": "lua",
     "signature": 'lua(code, timeout_ms=5000, session=None, detail=None, http_timeout=None)',
     "interpreter": ".venv", "path": "minworld_mcp/native_bridge.py",
     "summary": "Python 侧直接调 7801 桥执行 Lua（内部模块间调用无需 confirm；返回 {ok, results, ...}）"},
    {"module": "minworld_mcp.native_bridge", "func": "block_write",
     "signature": 'block_write(obj, items=None, name="World", slot=85, src=3, ...)',
     "interpreter": ".venv", "path": "minworld_mcp/native_bridge.py",
     "summary": "Python 侧直接调 C++ /block_write 槽 85 批量写块"},
    {"module": "minworld_mcp.native_bridge", "func": "status / ensure_injected / auto_inject",
     "signature": "status() / ensure_injected(pid=None, wait_s=8.0) / auto_inject(...)",
     "interpreter": ".venv", "path": "minworld_mcp/native_bridge.py",
     "summary": "桥健康查询与自动注入（已移除 official_bridge 7800 探活兜底）"},
    {"module": "minworld_mcp.route_c_local", "func": "import_obj_local",
     "signature": 'import_obj_local(input_path, name="", desc="", file_type=0, apply=True, target="host_player", restore_after=False, texture_path="", expected_submesh=0, verify_timeout=8.0, flip_z=False, target_height=2.0)',
     "interpreter": ".venv", "path": "minworld_mcp/route_c_local.py",
     "summary": "路线 C 纯 API 导入核心：规范化 body.obj/body.png → EncryptFile → 离线解密+完整路径 GetModelZipFileResType 校验 → AddNewResource(needUpload=false) → 几何验证挂载"},
    {"module": "minworld_mcp.route_c_local", "func": "mount_and_verify",
     "signature": 'mount_and_verify(model_str, target="host_player", restore_after=False, expected_submesh=0, verify_timeout=8.0)',
     "interpreter": ".venv", "path": "minworld_mcp/route_c_local.py",
     "summary": "挂载 UGCObj_<lid> 并用 cmp 几何指标验证（含默认兜底护栏；失败或 restore_after 自动逆序恢复宿主）"},
    {"module": "minworld_mcp.route_c_local", "func": "remove_local_resource / inspect_encrypted_uasset",
     "signature": 'remove_local_resource(logic_id, confirm=False, delete_file=True) / inspect_encrypted_uasset(uasset_path, password=ZIPCRYPTO_PASSWORD)',
     "interpreter": ".venv（后者纯离线，.venv/系统均可）", "path": "minworld_mcp/route_c_local.py",
     "summary": "本地资源安全删除（拒删 serverId 非空）/ Python 离线解密校验官方加密包内容"},
    {"module": "minworld_mcp.quick_ops", "func": "model_quick / scene_commit",
     "signature": 'model_quick(input_path="", model_str="", asset_id="", ...) / scene_commit(blocks=None, box=None, models=None, teleport=None, confirm=False, ...)',
     "interpreter": ".venv", "path": "minworld_mcp/quick_ops.py",
     "summary": "纯路线 C 带缓存快路径 / 声明式方块+模型+传送事务（已移除 run_full_import UI 回退）"},
    {"module": "minworld_mcp.session_bootstrap", "func": "ensure_logged_in_map（可直接 CLI）",
     "signature": "ensure_logged_in_map(world_id=31024076992189, *, launch_if_missing=True, overall_timeout_s=240.0, ...)",
     "interpreter": ".venv", "path": "minworld_mcp/session_bootstrap.py",
     "summary": "一键游戏拉起 → 桥注入 → API 登录 → API 进图编辑态（实测冷启动 ~45.5s）。CLI：./.venv/Scripts/python.exe -m minworld_mcp.session_bootstrap <worldid>"},
    {"module": "minworld_mcp.slot_policy", "func": "check / load_kb",
     "signature": "check(bridge_policy=None, rtti=None) / load_kb()",
     "interpreter": ".venv", "path": "minworld_mcp/slot_policy.py",
     "summary": "核对在线桥槽位白名单与 slot_semantics.json 知识库一致性，返回自愈建议"},
    {"module": "minworld_mcp.ui_fallback", "func": "adaptive / execute_fallback_steps",
     "signature": "adaptive(api_fn, ui_steps=None, reason='', confirm=False, max_wait_s=10.0, hwnd=None, bridge=None) / execute_fallback_steps(bridge, steps, reason, confirm=False, hwnd=None)",
     "interpreter": ".venv", "path": "minworld_mcp/ui_fallback.py",
     "summary": "适应性 UI 备选：API 先行+超时/失败兜底 FGUI 语义步骤（confirm+reason 门控，MW_UI_FALLBACK=0 停用；语义选择器优先、盲坐标仅显式 fallback）"},
    {"module": "minworld_mcp.brief", "func": "build_brief",
     "signature": "build_brief() -> dict",
     "interpreter": ".venv", "path": "minworld_mcp/brief.py",
     "summary": "mw_brief 实现：一次调用聚合桥/游戏/路线C台账/资产/审计/技能证据（全节容错，证据先行入口）；map_state 节含 cur_world/world_type/player_pos 与玩法态挂载警示（信息获取第一通道，决策前必读）"},
    {"module": "tools.asset_router（L1 程序快路径）", "func": "run / run_pipeline / register / record_resolution",
     "signature": "run(intent, params, confirm, brief_state) -> contract / run_pipeline(specs, parallel=True) / register(...) / record_resolution(tags, used_tools)",
     "interpreter": ".venv", "path": "tools/asset_router.py",
     "summary": "三层路由执行器：意图标签→master_index 配方→probe(TTL 缓存)→precondition 断言→执行→postcondition 断言；escalate 四级带 context_pack；L2 走通链路经 record_resolution/register 回写降级为 L1（MCP 暴露见 mw_route_exec）"},
    {"module": "minworld_mcp.deep_ops", "func": "check_deep_gate / deep_callv / deep_probe",
     "signature": "check_deep_gate(confirm, reason) / deep_callv(obj, name='', func='', slot=None, arg1..arg5=0, coord='', timeout=10.0) / deep_probe(kind='probe'|'objects'|'logs', ...)",
     "interpreter": ".venv", "path": "minworld_mcp/deep_ops.py",
     "summary": "T3 深层原生门控与包装：MW_DEEP_NATIVE=0 停用；slot 形式优先（活虚表+RTTI 校验）；调用前必须持 mw_brief 证据"},
]

OFFLINE_TOOLS = [
    {"path": "tools/gen_plan_dataset.py", "interpreter": "任意 Python（纯 stdlib）",
     "cmd": "python tools/gen_plan_dataset.py [--per-template N] [--seed S]",
     "purpose": "【D0 蒸馏数据集】结构化任务模板×参数网格→金标 Plan IR（零自然语言）；输出 runtime/training/plans_dataset.jsonl + vocab.json（学生网络词表与输入 schema）"},
    {"path": "tools/version_rebase.py", "interpreter": "系统 python（需 capstone）",
     "cmd": "python tools/version_rebase.py rebase [--apply] [--update-manifest] / init-baseline",
     "purpose": "【版本重算主工具】模块 SHA256 漂移、11 个掩码签名函数锚点重定位、ZipCrypto 密码重提取+官方包真解密验证、Lua↔C 绑定自动重提 diff、lua51 导出重列"},
    {"path": "tools/build_capability_index.py", "interpreter": "任意 Python（纯 stdlib）",
     "cmd": "python tools/build_capability_index.py [--check]",
     "purpose": "重新生成 docs/capability_index.md 与 runtime/capability_index.json（与 server.py 工具集强一致）"},
    {"path": "tools/extract_lua_bindings.py", "interpreter": "系统 python（需 capstone）",
     "cmd": "python tools/extract_lua_bindings.py <game_dir> --auto-range [--out runtime/lua_bindings]",
     "purpose": "Lua↔C 2007 对绑定提取器；--auto-range 用 setBlockEx 字符串 xref 自动定位巨型注册函数（版本抗漂移）"},
    {"path": "tools/lj_dis_clean.py", "interpreter": "系统 python（或任意装有依赖的 Python）",
     "cmd": "python tools/lj_dis_clean.py <file.luac> [--filter 函数名]（或 import disasm_file(path) 返回文本）",
     "purpose": "带校准 lua_opmap_full.json 与 FR2 双槽 CALL 实参窗口语义的干净 LuaJIT 反汇编器（替代旧 lj_dis.py）"},
    {"path": "tools/lj_dis.py", "interpreter": "系统 python",
     "cmd": "python tools/lj_dis.py ...", "purpose": "早期反汇编器（opcode 标注有旧误标，新工作优先用 lj_dis_clean.py）"},
    {"path": "tools/pe_xref.py", "interpreter": "任意 Python（纯 stdlib）",
     "cmd": "python tools/pe_xref.py <dll路径>（库用法：PE(path).find_strings / lea_refs_to / call_refs_to / find_fn / r2o）",
     "purpose": "最小纯 Python PE32+ 解析器（节表、.pdata 精确函数边界、字符串搜索与 RIP 相对 LEA/E8 call 交叉引用）；手工重定位函数锚点的核心库"},
    {"path": "tools/thunk_map.py", "interpreter": "任意 Python（纯 stdlib）",
     "cmd": "python tools/thunk_map.py <game_dir> <vtable_rva_hex> [--maxfuncs 80] [--resolve]（库用法：PeRaw(dll_path)）",
     "purpose": "PeRaw 解析节表/导入表 IAT/导出表/cstr/虚表槽；map_vtable 展开 thunk 跳转目标"},
    {"path": "tools/vtable_disasm.py", "interpreter": "系统 python（需 capstone）",
     "cmd": 'python tools/vtable_disasm.py "<game_dir>/libSandboxGame.dll" World --slots 80-132 --json',
     "purpose": "按类名或虚表 RVA 展开虚表槽并反汇编指定槽号函数（槽 85 等重核用）"},
    {"path": "tools/sdk_verify.py", "interpreter": "系统 python（纯 stdlib）",
     "cmd": 'python tools/sdk_verify.py --dll "<game_dir>/libSandboxGame.dll" --sdk-dir "<DumpSDK目录>" --json runtime/sdk_verify_report.json',
     "purpose": "MSVC x64 RTTI（COL/TypeDescriptor/vtable）布局无关版本漂移比对（不信旧 SDK 绝对 RVA）"},
    {"path": "tools/blockop_disasm.py", "interpreter": "系统 python（需 capstone）",
     "cmd": 'python tools/blockop_disasm.py "<dll路径>" <目标> [--slots ...] [--json]',
     "purpose": "BlockOperation 写链反汇编辅助（早期方块写路径分析工具）"},
    {"path": "tools/exports_map.py", "interpreter": "任意 Python（纯 stdlib）",
     "cmd": "python tools/exports_map.py <game_dir> [--out runtime/exports_map.json]",
     "purpose": "导出符号映射表生成（runtime/exports_map.json，约 8.5MB，本地用不入库）"},
]

KEY_FILES = [
    {"path": "docs/skills/README.md", "git": True, "kind": "类 Skill 分层模型与证据先行纪律",
     "purpose": "T0/T1/T2/T3/T3-offline 分层定义、逐级升级规则、技能配方索引（机器版 docs/skills/index.json）"},
    {"path": "docs/high_value_knowledge.md", "git": True, "kind": "高价值未公开资产册",
     "purpose": "ZipCrypto 密码与格式、Lua↔C 关联、槽 85、未公开 API、FR2 编码、桥重编命令的置顶权威索引"},
    {"path": "docs/function_links_registry.md", "git": True, "kind": "函数联系总表（强制登记）",
     "purpose": "所有已逆向/实测函数联系的参数、栈位、RVA/行号与证据路径（先查表再逆向，禁止重复反汇编）"},
    {"path": "docs/capability_index.md", "git": True, "kind": "任务进度与工具索引（人读）",
     "purpose": "本文件：由 tools/build_capability_index.py 生成，勿手改工具表"},
    {"path": "runtime/capability_index.json", "git": True, "kind": "工具与资产索引（机器读）",
     "purpose": "46 个工具精确签名与元数据（含层级标签）+ 技能索引 + Python API + 离线工具 + 核心文件路径，供 agent 直接程序读取"},
    {"path": "docs/route_c_progress.md", "git": True, "kind": "任务进度主档",
     "purpose": "当前阶段状态、纯 API 标准序列、方法论与近期进展流水"},
    {"path": "runtime/route_c_progress.json", "git": True, "kind": "REA 机器进度台账",
     "purpose": "Evidence（区分 static_disasm / runtime_observed）/ Obligations（RC-O1~O6 全 closed）/ Residual unknowns / key_mappings"},
    {"path": "docs/version_rebase_playbook.md", "git": True, "kind": "版本重算手册",
     "purpose": "版本更新后什么变什么不变、重算路线、手工字符串锚点法、槽/桥/opcode 重算与冒烟清单"},
    {"path": "runtime/version_manifest.json", "git": True, "kind": "版本锚点基线",
     "purpose": "7 个模块 SHA256、11 个函数掩码签名与基线 RVA、lua51 导出基线、1732 个 Lua 绑定基线名"},
    {"path": "runtime/lua_bindings.csv", "git": True, "kind": "Lua↔C 绑定全表（表格）",
     "purpose": "2007 对注册对平面表，支持 diff 查版本变更；同目录 .json/.md 一并 git 追踪"},
    {"path": "runtime/exact_bindings.json", "git": True, "kind": "运行时精确绑定映射",
     "purpose": "运行时观测校准的 Lua 名 → C 绑定精确表（runtime_observed 权威，版本大改后需重导）"},
    {"path": "runtime/lua_opmap_full.json", "git": True, "kind": "自定义 LuaJIT opcode 映射",
     "purpose": "游戏 FR2 双槽帧自定义 opcode 号 → 指令名（CALL=66 等校准成果）"},
    {"path": "minworld_mcp/resources/slot_semantics.json", "git": True, "kind": "虚表槽位知识库",
     "purpose": "已验证槽签名/参数编码/实测记录/黑名单（World:85 等）；镜像桥内 kVettedSlots"},
    {"path": "runtime/asset_registry.json", "git": False, "kind": "内容哈希模型登记表",
     "purpose": "源模型文件 sha256+打包变体 → 已验证 model_str/asset_id（本机运行状态，可用 MW_ASSET_REGISTRY 覆盖路径）"},
    {"path": "minworld_mcp/native/mw_bridge.dll", "git": True, "kind": "原生桥二进制（v2.7.8）",
     "purpose": "源码同目录 mw_bridge.cpp，clang++ 重编命令见 high_value_knowledge.md §5"},
]

REMOVED_CAPABILITIES = {
    "reason": "2027-01-01 架构收敛：删除低能、不抗版本更新（像素/UI/硬编码地址盲调）与重复的通道能力；MCP 工具由 88 精简至 37，随后按用户指令把 FGUI 适应性保留为门控应急备选（T2：mw_ui_tree_probe / mw_ui_fallback），再建类 Skill 分层架构（mw_brief 证据包 + T3 深层门控 mw_native_callv/mw_native_probe），最后落 b 路线运行时工具面管理 mw_toolset（compact/build/debug/full 四档），现行共 43。全部保留在 git 历史（提交前版本）可追溯，但禁止把旧通道当主链恢复。",
    "removed_mcp_tools_groups": {
        "Lua 重复入口与 7800 盲发回退": ["mw_lua_run", "mw_native_lua（功能并入 mw_lua_exec 的 session 参数）", "MW_7800_FALLBACK 环境变量默认回退逻辑", "native_bridge.try_lua", "ensure_injected 里的 official_bridge.lua_run 探活兜底"],
        "7800 HTTP 三套重复客户端": ["mw_7800_status/resources/prefabs/node/component/property_set/ui/blueprints/script_set", "mw_official_mcp_status", "mw_official_mcp_call", "对应模块 minworld_mcp/official_bridge.py 与 official_mcp.py（已 git rm）"],
        "FGUI 与 Win32 UI 点击驱动": ["mw_fgui_probe/snapshot/find/hit/act（独立工具包装删；语义算子经 ui_fallback 模块以门控方式恢复）", "mw_ui_click/hotkey/type_text/fill_file_dialog/coord_convert/list_windows/ui_shot", "mw_world_to_screen/world_coords/axis_marker", "mw_input_helper 工具包装", "模块 fgui_client.py 已重构为门控备选 minworld_mcp/ui_fallback.py（语义优先+confirm/reason 门控，非主链，仅 API 失效/超时兜底）"],
        "FGUI 模型导入与碎零件包装": ["mw_model_prepare_package", "mw_model_import_auto", "mw_model_quick（MCP 包装删除，纯路线 C 逻辑保留在 quick_ops.model_quick）", "mw_model_import_local_api（更名 mw_model_import）", "mw_model_discover_candidates", "mw_save_import_profile", "mw_model_attach/remove_part/play_anim", "mw_item_add_part/del_part", "模块 importer.py 与 import_events.py（已 git rm）"],
        "裸内存/盲虚表探针与日志噪音": ["mw_native_callv", "mw_native_callv_slot", "mw_native_probe", "mw_native_objects（工具包装删；session_cache 内部 Python 调用保留以解析 World 句柄）", "mw_native_api（深扫 _G 触发 __index 风险）", "mw_native_modules/capabilities/logs/clear_logs/log_event/stream/watch"],
    },
    "preserved_high_value_instead": "方块批量写保留带护栏的 mw_native_block_write（槽 85）；官方编辑器能力保留 7801 直调官方 Lua 模块的 mw_official_tool；截图保留被动 mw_ui_screenshot；一切底层诊断可临时走 mw_lua_exec 或本地脚本。",
}

PROGRESS_SNAPSHOT = {
    "as_of": "2027-01-01",
    "authoritative_progress_files": ["docs/route_c_progress.md", "runtime/route_c_progress.json"],
    "closed_obligations": ["RC-O1", "RC-O2", "RC-O3", "RC-O4", "RC-O5", "RC-O6", "BOOT-O1"],
    "route_c_stages": "Stage 1–5 全部 verified（OBJ 通道纯 API 本地导入→加密→零上传注册→真实几何挂载→安全清理全闭环）",
    "login_bootstrap": "桥 v2.7.8 + session_bootstrap.py 冷启动到地图编辑态实测 45.5s，ui_timeouts=0",
    "mcp_surface": "88 -> 45 个工具（37 纯 API + 2 门控应急 UI 备选 + mw_brief 决策证据包 + 2 个 T3 门控深层原生逃生舱 + mw_toolset 运行时工具面管理 + mw_plan_student D1 蒸馏学生提案者），分层模型 docs/skills/README.md；轻任务 compact 档实测省 83% 描述 token；pytest 全绿",
    "open_items_non_blocking": [
        "OMOD 通道（assetType=1，根目录 body.omod，ModelImportExe .mesh 产物可能归属此通道）尚未打通 —— 可选扩展",
        ".fbx 直接路线 C 未封装（当前先离线转 .obj 或 .glb，.glb 已内置支持） —— 可选扩展",
        "第三人称无遮挡实物渲染截图补拍（几何证据已充分，纯视觉展示） —— 可选",
        "U-RC-03（ReadDesc 通用分支参数语义，OBJ 链不依赖）与 U-LOGIN-01（登录重试网络边界） —— 开放参考项",
        "任务 #43（云端上传审核模型复测）保留 pending 作历史对照（本地路线 C 已替代其业务用途）",
    ],
}


def extract_tool_signatures() -> dict[str, str]:
    src = SERVER_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and any("mcp.tool" in ast.unparse(d) for d in node.decorator_list):
            args = []
            pos_args = node.args.posonlyargs + node.args.args
            defaults = [None] * (len(pos_args) - len(node.args.defaults)) + list(node.args.defaults)
            for a, d in zip(pos_args, defaults):
                s = a.arg
                if d is not None:
                    s += "=" + ast.unparse(d)
                args.append(s)
            if node.args.vararg:
                args.append("*" + node.args.vararg.arg)
            for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults):
                args.append(a.arg + ("=" + ast.unparse(d) if d is not None else ""))
            out[node.name] = f"{node.name}({', '.join(args)})"
    return out


def render() -> tuple[str, dict]:
    sigs = extract_tool_signatures()
    assert set(TOOL_META) == set(sigs), (
        f"TOOL_META 与 server.py 工具集不一致: 多余={set(TOOL_META)-set(sigs)}, 缺失={set(sigs)-set(TOOL_META)}"
    )
    groups: list[str] = []
    for g, *_ in TOOL_META.values():
        if g not in groups:
            groups.append(g)

    tools_json = []
    for name, (group, summary, confirm_req, example) in TOOL_META.items():
        tools_json.append({
            "name": name, "group": group, "tier": TOOL_TIERS.get(name, "T1"),
            "signature": sigs[name],
            "summary": summary, "confirm_required": confirm_req, "example": example,
        })

    skills_idx_path = REPO_ROOT / "docs" / "skills" / "index.json"
    skills_idx = json.loads(skills_idx_path.read_text(encoding="utf-8")) if skills_idx_path.exists() else []

    machine = {
        "schema": 1,
        "generator": "tools/build_capability_index.py（请勿手改本 JSON 与对应 md 的工具表；改 TOOL_META 后重跑生成器）",
        "mcp_tool_count": len(tools_json),
        "mcp_tools": tools_json,
        "skills": skills_idx,
        "python_apis": PYTHON_APIS,
        "offline_tools": OFFLINE_TOOLS,
        "key_files": KEY_FILES,
        "progress_snapshot": PROGRESS_SNAPSHOT,
        "removed_capabilities": REMOVED_CAPABILITIES,
    }

    L = [
        "# 任务进度与工具索引表（易调用 · 抗过期）",
        "",
        "> **本文件由 `python tools/build_capability_index.py` 自动生成，请勿手改工具表。**",
        "> 改工具签名后运行该生成器即可同步刷新 `docs/capability_index.md` 与机器可读 `runtime/capability_index.json`（单测强制一致）。",
        "> 给下一个 agent 的读序：① 本表（找工具与进度）→ ② `docs/high_value_knowledge.md`（未公开高价值资产）→ ③ `docs/function_links_registry.md`（精确参数与 RVA）→ ④ 版本更新先读 `docs/version_rebase_playbook.md`。",
        "",
        "---",
        "",
        "## 0. 当前任务进度快照（权威进度以路线 C 两份固定文件为准）",
        "",
        f"- **权威进度文件**：`docs/route_c_progress.md` 与机器台账 `runtime/route_c_progress.json`（REA Evidence/Obligation/Residual-unknown）。",
        f"- **已关闭义务**：`{'`、`'.join(PROGRESS_SNAPSHOT['closed_obligations'])}`（全部 `closed`）。",
        f"- **路线 C 阶段**：{PROGRESS_SNAPSHOT['route_c_stages']}。",
        f"- **登录引导**：{PROGRESS_SNAPSHOT['login_bootstrap']}。",
        f"- **MCP 工具面**：{PROGRESS_SNAPSHOT['mcp_surface']}。",
        "- **当前未决项（全部非阻塞主链）**：",
    ]
    L += [f"  - {x}" for x in PROGRESS_SNAPSHOT["open_items_non_blocking"]]
    L += ["", "---", "", f"## 1. MCP 工具索引（共 {len(tools_json)} 个，全部走纯 API / 原生桥）", ""]
    for g in groups:
        L.append(f"### {g}")
        L.append("")
        L.append("| 工具 | 层级 | 精确签名 | 用途与说明 | 需 confirm | 调用示例 |")
        L.append("|---|---|---|---|---|---|")
        for t in tools_json:
            if t["group"] != g:
                continue
            ex = t["example"].replace("|", "\\|")
            L.append(f"| `{t['name']}` | {t['tier']} | `{t['signature']}` | {t['summary']} | {'是' if t['confirm_required'] else '否'} | `{ex}` |")
        L.append("")

    L += [
        "---",
        "",
        "## 1.5 技能配方索引（类 Skill 架构；证据先行纪律见 docs/skills/README.md）",
        "",
        "| 配方 | 层级 | 触发条件 | 路径 |",
        "|---|---|---|---|",
    ]
    for s in skills_idx:
        L.append(f"| {s['name']} | {s['tier']} | {s['trigger']} | `{s['path']}` |")
    L.append("")

    L += [
        "---",
        "",
        "## 2. Python 模块直接调用接口（写脚本或内部封装时，优先直接 import，比包一层 MCP 更快）",
        "",
        "> 解释器标注 `.venv` 的用仓库 `./.venv/Scripts/python.exe`（含 pywin32）；若从 `runtime/` 目录下脚本运行，加 `PYTHONPATH=.` 把仓库根加入 `sys.path`。",
        "",
        "| 模块.入口 | 精确签名 | 解释器 | 源码路径 | 用途 |",
        "|---|---|---|---|---|",
    ]
    for a in PYTHON_APIS:
        L.append(f"| `{a['module']}.{a['func']}` | `{a['signature']}` | {a['interpreter']} | `{a['path']}` | {a['summary']} |")

    # 2.5 资产知识视图（master_index 编译产物：唯一权威在 runtime/assets/master_index.json，此处只读生成）
    L += [
        "",
        "### 2.5 资产知识视图（`runtime/assets/master_index.json` 编译；查询用 `tools/asset_router.py`）",
        "",
        "| 条目 | 域 | 状态 | intent 标签 | 边界摘要 | 配方 |",
        "|---|---|---|---|---|---|",
    ]
    try:
        mi = json.loads((REPO_ROOT / "runtime" / "assets" / "master_index.json").read_text(encoding="utf-8"))
        for eid, e in mi.get("entries", {}).items():
            tags = "、".join(e.get("intent_tags") or [])
            bnd = (e.get("boundary") or e.get("summary") or "")[:90].replace("|", "\\|").replace("\n", " ")
            rp = f"`{e['recipe_path']}`" if e.get("recipe_path") else "—"
            L.append(f"| `{eid}` | {e.get('domain','?')} | {e.get('status','?')} | {tags} | {bnd} | {rp} |")
    except Exception as ex:  # noqa: BLE001
        L.append(f"| (master_index unreadable: {ex}) | | | | | |")

    L += [
        "",
        "---",
        "",
        "## 3. 离线逆向与重算工具索引（`tools/` 目录）",
        "",
        "| 工具脚本 | 解释器要求 | 调用命令 / 库入口 | 用途 |",
        "|---|---|---|---|",
    ]
    for t in OFFLINE_TOOLS:
        L.append(f"| `{t['path']}` | {t['interpreter']} | `{t['cmd']}` | {t['purpose']} |")

    L += [
        "",
        "---",
        "",
        "## 4. 核心数据资产与映射文件位置表",
        "",
        "| 路径 | git 追踪 | 类别 | 内容与更新方式 |",
        "|---|---|---|---|",
    ]
    for f in KEY_FILES:
        L.append(f"| `{f['path']}` | {'是' if f['git'] else '否（本地状态）'} | {f['kind']} | {f['purpose']} |")

    L += [
        "",
        "---",
        "",
        "## 5. 已删除的低能 / 重复 / 不抗版本更新能力（防复活备忘）",
        "",
        f"> {REMOVED_CAPABILITIES['reason']}",
        "",
        f"- **替代去向**：{REMOVED_CAPABILITIES['preserved_high_value_instead']}",
        "",
        "| 已删除类别 | 被删内容（禁止作为主链路重新引入） |",
        "|---|---|",
    ]
    for k, items in REMOVED_CAPABILITIES["removed_mcp_tools_groups"].items():
        L.append(f"| {k} | {'；'.join(items)} |")
    L.append("")

    return "\n".join(L), machine


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="只校验文件是否最新，不写入")
    args = ap.parse_args()
    md, machine = render()
    js = json.dumps(machine, ensure_ascii=False, indent=2) + "\n"
    if args.check:
        ok = (MD_PATH.is_file() and MD_PATH.read_text(encoding="utf-8") == md
              and JSON_PATH.is_file() and JSON_PATH.read_text(encoding="utf-8") == js)
        print("capability index up-to-date:", ok)
        return 0 if ok else 1
    MD_PATH.write_text(md, encoding="utf-8")
    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(js, encoding="utf-8")
    print(f"wrote {MD_PATH} ({len(md)} chars) and {JSON_PATH} ({machine['mcp_tool_count']} MCP tools)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
