# 路线 C 任务进度总档（Route C Progress Master）

> **固定路径（用户明确要求，跨会话唯一权威进度源）**
> - 人类可读主档（本文件）：`D:\Project\MIINIWORLD\MINIWORLDMCP\docs\route_c_progress.md`
> - 机器可读 REA 式台账 JSON：`D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\route_c_progress.json`
> - 自动更新辅助模块：`D:\Project\MIINIWORLD\MINIWORLDMCP\minworld_mcp\progress_ledger.py`
> - 函数联系强制总表：`D:\Project\MIINIWORLD\MINIWORLDMCP\docs\function_links_registry.md`
>
> **工作纪律**
> 1. **开工先读本文件与总表**（再查已有 dump），严禁重复做已打通的工作或重复反汇编已有成果。
> 2. **每取得有用进展立即写入进度文件**：推荐调用 `minworld_mcp.progress_ledger.record_progress(...)`（同步原子更新 JSON 台账并向本文件「进展流水」追加条目），有重大状态变化时同步更新下表「分阶段状态」。
> 3. 新取得的任何函数联系必须同步登记进 `docs/function_links_registry.md`。

最后初始化：2027-01-01 19:35（机器可读最新状态与更新时戳以 `runtime/route_c_progress.json` 的 `updated_at` 为准）

---

## 0. 一句话现状（Where we are）

> **【2027-01-01 22:00 架构收敛与资产保护更新（覆盖下文历史工具名与工具数）】**
> - MCP 工具面已由 88 收敛为 **37 个纯 API 高价值工具**，并按用户指令把 FGUI 适应性保留为门控应急备选（模块 `minworld_mcp/ui_fallback.py` + 工具 `mw_ui_tree_probe` / `mw_ui_fallback`，现行共 **39** 个工具；备选仅 API 失效/超时后启用，confirm+reason 强制门控，`MW_UI_FALLBACK=0` 可停用）。下文历史流水中的 `mw_model_import_local_api` 与 `mw_model_quick(prefer_local_api=True)` 现已统一为 **`mw_model_import`**（内部调 `quick_ops.model_quick` → `route_c_local.import_obj_local` / `mount_and_verify`）；`mw_model_local_remove` 保留原名；`mw_model_import_auto` / `mw_model_prepare_package` / `mw_model_quick` 不再作为 MCP 工具暴露（Python 函数 `quick_ops.model_quick` 保留内部复用）。
> - 已彻底删除 `official_bridge.py` / `official_mcp.py` / `importer.py` / `import_events.py` / `fgui_client.py` 模块与 `mw_lua_run` 的 7800 盲发回退，**所有 Lua 只走 7801 原生桥**（不可用时返回结构化 `NATIVE_BRIDGE_UNAVAILABLE`，绝不静默回退）。
> - **下一个 agent 优先读的四份入口**：
>   1. `docs/capability_index.md`（42 工具精确签名 / Python API / 离线工具 / 核心文件路径索引，由 `tools/build_capability_index.py` 自动生成，机器版 `runtime/capability_index.json`）；
>   2. `docs/high_value_knowledge.md`（官方未公开高价值资产总册：ZipCrypto 密码 `M1N1w;,UGC_aSS5t`、官方 OBJ 包格式、Lua↔C 2007 绑定、FR2 自定义 opcode、虚表槽位与内部 API 精确参数）；
>   3. `docs/version_rebase_playbook.md` + `tools/version_rebase.py`（版本更新一键重算：系统 `python tools/version_rebase.py rebase`，基线 `runtime/version_manifest.json`）；
>   4. `docs/function_links_registry.md`（§6.5 起为最新函数与锚点联系）。

- **登录「出现可登录按钮后还要等 5 分钟」已根治**：原生桥升 **v2.7.7**（自动跟踪 Lua 线程 tid、优先绑响应正常的窗口、超时/投递失败自动解绑重选）+ 新建 `minworld_mcp/session_bootstrap.py`，冷启动到地图编辑态实测 **45.5 秒**（其中登录按钮就绪后约 0.2s 完成点击，点击到进图约 23s）。
- **路线 C（OBJ 场景模型通道）已全链路打通并封装进 MCP，全程零 UI、零云上传、零审核**：`.obj`（或 `.glb` 离线转 OBJ）按官方实物格式打包为根目录 **`body.obj` + `body.png`**（外加 `EncryptFile` 注入的 `desc.json`）→ `mrm:EncryptFile` 产出官方 ZipCrypto `.uasset` → `curMap:AddNewResource(needUpload=false, fileType=0或50)` 本地注册并 `Save()` → 模型串 **`UGCObj_<logicId>`** 挂载到真实 `Model` 组件后实测 **`submesh=1, matcount=1, IsLoadModelFinished=true`**（8 次连续轮询稳定，区别于负对照兜底 `submesh=3` 与坏 `.mesh` 包 `submesh=0`），测试后宿主 100% 恢复 `skin_259`（`submesh=3, matcount=3, custom=false`），所有测试资源/文件已清理隔离。
- **已上线 MCP 工具与模块（2027-01-01 收敛后现行口径）**：`minworld_mcp/route_c_local.py`（纯 Python + 原生桥 Lua API）；MCP 唯一默认导入工具 **`mw_model_import`**（合并原 `mw_model_import_local_api` 与 `mw_model_quick(prefer_local_api=True)`，缓存命中走纯 API 几何验证挂载）与 **`mw_model_local_remove`**。当前全工程 MCP 工具共 **39** 个（37 纯 API + 2 个门控应急 FGUI 备选 `mw_ui_tree_probe`/`mw_ui_fallback`），全量测试 **100 passed, 1 skipped**（skip 为 `.venv` 无 capstone）+ 系统 Python capstone 断言通过。
- **关键认知修正（避免重复踩坑）**：`assetType=2`（OBJ）运行时包官方实物（本机 22 个官方 Mod `.uasset` 解密实证）内部就是**原始 `.obj` 文件 + `body*.png` 贴图**，**不需要** `ModelImportExe modelType=0` 产出的 `.mesh`/`.importer`（那是模型库/方块中间格式，塞入 OBJ 包会导致 `submesh=0`）。`UgcAssetMgr:GetModelZipFileResType` 必须传**完整 OS 路径**（传 `data/w...` 相对路径恒返回 `-1`，不是包不合格！）。

---

## 1. 从 REA（https://github.com/morluto/rea）学到的机制与本工程落地

本轮重新研读了 REA 仓库 README、`docs/rea-guide.md`、`docs/getting-started/mcp-prompts.md`、`docs/reference/reconstruction-obligation-ledgers.md`。REA 本体的外部反汇编后端（Hopper/Ghidra/IDA/LLDB）在本机不可用，且附加调试器会被游戏 ACE 防护拦截，因此**不引入 REA 运行时服务**，而是吸收其四个核心设计落地为本地文件与模块契约：

| REA 设计概念 | REA 原文核心思想 | 本工程落地位置 |
|---|---|---|
| **Evidence model**（`evidence_format: 2`） | 每条证据带 `subject.identity`（锁定二进制版本指纹）与 authority/confidence：**静态反汇编证据 ≠ 运行时观测证据**；「A static-only source cannot close a runtime or process claim」 | JSON 台账 `subject_identities`（已记录 `libSandboxGame.dll` SHA256 = `b37c5f3a...1cd1a7846`，所有 RVA 均相对此版本，禁止写死 ASLR VA）+ `evidence[]`（每条标注 `authority: static_disasm / runtime_observed`） |
| **Obligation Ledger（义务台账）** | 每个声明有稳定 `obligation_id` 与 `obligation_version`；只有 verifier `status: "pass"` 且满足所需用例证据时才关闭；需求变化递增版本使旧证明失效（`inapplicable`）而非静默沿用 | JSON `obligations[]`（如 `RC-O1`～`RC-O6`、`BOOT-O1`），`route_c_stages` 与之对应；例如「`SetModel` 返回 true」不能关闭 `RC-O4`（要求真实网格几何/渲染证据） |
| **Residual unknowns（未决未知项台账）** | 显式记录 `unknown_id / question / supporting_evidence_ids / contradicting_evidence_ids / status / next_evidence_needed`，不把未知当已知反复盲试 | JSON `residual_unknowns[]`（`U-RC-01`～`U-RC-03`、`U-LOGIN-01`），开工先查未决项决定下一步只收集哪项证据 |
| **Guided workflows / check-first** | 低成本引导 agent：先查已留存 Evidence 与未知项，区分「观察 / 推断 / 未知」再动手 | 本文件 §0～§2 + `progress_ledger.py` 作为统一读写入口；函数总表顶部「先查表再动手」纪律 |

---

## 2. 路线 C 分阶段状态与精确调用链

### 分阶段状态表

| 阶段 | 内容 | 状态 | 关键证据 / 产物 |
|---|---|---|---|
| Stage 1 | 模型离线归一化（OBJ 通道直接规范化原始 `.obj` + 贴图；`.glb` 可经 `model_tools.glb_to_obj_and_png` 转 OBJ；`ModelImportExe modelType=0` 的 `.mesh` 不是 OBJ 通道输入） | ✅ verified | 22 个官方 OBJ `.uasset` 离线解密实证包内为 `body.obj`/`body0.obj` + `body*.png` + `desc.json`（`EV-OBJZIP-FORMAT`）；`ModelImportExe modelType=0` 离线 Assimp 转换 0.8s 亦可用作其它中间格式来源 |
| Stage 2 | 本地加密 `.uasset` 打包（官方 ZipCrypto + 根目录 `desc.json`） | ✅ verified | `mrm:EncryptFile` → `ZipAssets` 产出 flags=`0x0003` ZipCrypto 加密包，内置密码 `M1N1w;,UGC_aSS5t`（`EV-ZIPCRYPTO-PWD`）；Python `zipfile` `pwd=` 可离线直接解密回读校验（`inspect_encrypted_uasset`） |
| Stage 3 | 地图本地资源注册（零上传） | ✅ verified | `AddNewResource(needUpload=false, fileType=0/50)` → `serverId=""`、`uploadVersion=0`、`Status=91`、`isLocal=true`，出现在 `GetInfosByAssetType(2)`，`Save()` 持久化（`EV-ADDNEW-LOCAL`） |
| Stage 4 | 场景 `UGCObj_<id>` 真实网格加载验证 + 测试残留清理 | ✅ **verified（已完成）** | `runtime/route_c_stage4_obj_zip_test.json`：`body.obj`+`body.png` 包在 `fileType=0` 与 `fileType=50` 下均稳定 `submesh=1, matcount=1, finished=true`（`EV-STAGE4-OBJZIP-MOUNT`）。宿主已复原；测试 lid 经 `RemoveResourceInfo({lid}, false)`+`Save()` 全部清除，`resourceList.data` 已验证无测试残留（`EV-RC05-CLEANUP`） |
| Stage 5 | 封装纯 API Python/Lua 模块接入 MCP（原 UI `importer.py` 已物理删除） | ✅ **verified（已完成）** | `minworld_mcp/route_c_local.py` + 现行 MCP 工具 `mw_model_import`（原 `mw_model_import_local_api` 与 `mw_model_quick(prefer_local_api=True)` 合并更名）、`mw_model_local_remove`。活体端到端 `runtime/route_c_module_live_e2e.json` 一次通过（`submesh=1`、`restored=true`），2027-01-01 收敛后 pytest **89 passed, 1 skipped**（`EV-ROUTE-C-MODULE-E2E`, `EV-MCP-PRUNE-37`） |

### 已验证的完整纯 API 打包 + 注册 + 挂载序列（可直接复用，模块已封装为 `route_c_local.import_obj_local`）

```lua
-- 前提：已在当前地图编辑态，mrm = UGCGetInst("UGCMapResourceMgr")，curMap = mrm:GetCurMap()
-- 1) 实例必须走 UGCClassList（全局 _G.UGCMapResourceImport 是 boolean 开关，不能取 .instance）
local impCls = UGCClassList.UGCMapResourceImport or ClassList.UGCMapResourceImport
local task = impCls.instance():PrepareImportTask(2) -- assetType=2(OBJ)；每次只做一个任务（temp/ 共享）

-- 2) Python 把 body.obj（原始 OBJ，o body + usemtl body，去掉 mtllib）和 body.png 写成普通未加密 zip
--    放到 %APPDATA%/miniworddata112/<task.zipDir>/<task.fileName>（必须在 PrepareImportTask 之后写！）

-- 3) 官方 ZipCrypto 加密打包（zip 根自动注入 desc.json；密码 M1N1w;,UGC_aSS5t，Python 可离线解密验证）
local okE, outPath = mrm:EncryptFile(task.logicId, task.dir, task.fileName, true, 2, name, desc, nil, nil, 1)
-- 校验包类型：必须传完整 OS 路径！UgcAssetMgr:GetModelZipFileResType("C:/.../s_xxx.uasset", true) == 2

-- 4) 本地注册（fileType=0 或 50 均已实测可加载；needUpload=false 绝不走云上传）
curMap:AddNewResource(task.logicId, 2, {
  name = name, desc = desc, fileSize = gFunc_getStdioFileSize(task.dir .. task.fileName),
  fileName = task.logicId, folderIndex = 0, fileType = 0, needUpload = false, serverId = "",
}, function() end)
curMap:Save()

-- 5) 模型串与真实几何验证：取真实组件表 cmp 后看 IsLoadModelFinished / GetSubmeshNum / GetMaterialCount
local modelStr = "UGCObj_" .. task.logicId -- 实测 crate 模型串 -> submesh=1, matcount=1, finished=true
-- 代理 mc 的 cmp 获取：local _, cmp = debug.getupvalue(mc.SetModel, 1)
-- 逆序恢复宿主：cmp:SetCustomModel(true) -> cmp:SetModel(origModel) -> 等1.2s -> cmp:SetCustomModel(origCustom)
-- 清理资源：curMap:RemoveResourceInfo({logicId}, false)（首参是 id 数组 table）+ curMap:Save()（会自动删对应 .uasset）
```

---

## 3. 登录 5 分钟卡点根因与改进数据（已闭环）

- **现象**：API 登录恢复脚本在屏幕上已出现可点击登录按钮后，仍卡住约 5 分钟才进入/推进。
- **根因链**（代码 + 服务端日志时间戳双重证实）：
  1. 旧桥 `mw_bridge.cpp`（≤2.7.6）`setup_window_hook()` 只挑注入时刻面积最大的可见窗口做 `GWLP_WNDPROC` 子类化（`g_hwnd` 非空时永不重选）。上次恢复脚本绑死了 `hwnd=0x5a096c (tid=5704)`。
  2. 窗口切换/登录流程后该窗口不再泵 `MW_WM_EXEC (WM_APP+0x4D)`，桥工作线程 HTTP `/health` 虽正常，但 UI 窗口消息不消费 `/lua`。
  3. 服务端每次 `exec_lua` 等 `timeout_ms + 2500 = 5500ms` 才超时，且 `g_exec_mu` 互斥串行；客户端 `timeout_ms=3000` HTTP 超时约 6.3s + 外层 `time.sleep(2)`，服务端日志实测精确间隔 **8.301s/次**，循环 `range(40)` → `40 × 8.3 ≈ 332s ≈ 5.5 分钟`。
- **修复**：
  - 桥 **v2.7.7**：`g_lua_tid`（`hook_lua_pcall`/`hook_lua_resume` 中记录）、`window_pumps_messages()`（`SendMessageTimeoutW(WM_NULL, SMTO_ABORTIFHUNG|SMTO_BLOCK, 250ms)`）、优先选 `tid == g_lua_tid` 且响应正常的窗口；`unhook_window()` + `g_rehook_needed` 在投递失败或超时后立即重绑；`/health` 暴露 `lua_tid`/`hwnd_tid`/`ui_timeouts`。
  - `minworld_mcp/session_bootstrap.py`：硬截止时间预算、单次 Lua 往返判 `IsMiniLobbyShown()` 或 `login_homepageAutoGen.ctrl.Btn_into_loginClick` 就绪即点（`LoginManager:InterruptPrivatePolicyCheck()` + `ctrl:Btn_into_loginClick()`）、严格校验 `/health.pid` 匹配当前 `MiniGameApp.exe` 进程、进图前把 `assets/omod/temp/` 下 `<256B` 可疑 `.uasset` 移入 `_quarantine/`。
  - `native_bridge.py`：`lua()` 新增可选 `http_timeout`（向后兼容）。
- **实测数据**：`python -m minworld_mcp.session_bootstrap 31024076992189` → 总 **45.5s**（launch 5.5s + inject 10.8s + login 25.8s + enter_map 3.3s）。当前会话游戏 PID **25952**，`lua_tid = hwnd_tid = 28548`，`ui_timeouts = 0`。
- 编译桥命令（**切勿加 `-fms-extensions`**）：
  `C:\msys64\ucrt64\bin\clang++.exe -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static -o ... minworld_mcp/native/mw_bridge.cpp -lws2_32 -lpsapi`

---

## 4. 映射关系专项索引（★ 可复用成果与映射表路径全表）

### 4.1 映射文件与工具资产绝对路径

| 类别 | 完整路径 | 内容与用法 |
|---|---|---|
| 函数联系总表 | `D:\Project\MIINIWORLD\MINIWORLDMCP\docs\function_links_registry.md` | 所有已确认函数联系单一事实源（含 libtolua 混淆符号密码本、RVA、栈位、Lua 行号） |
| 精确 tolua 绑定表 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\exact_bindings.json` | **2370 对**方法名 → 绑定函数 RVA（100% 锚点校验）。生成原理：tolua 注册三元组 `lea r8,[func]` 在 `lea rdx,[str]` **之前**，按 `call` 切块配对（注册器区间 `[0x1772f30,0x1782cfa)` 与 `[0x17f2890,0x17fda1d)`），杜绝窗口近似配对错位 |
| 主注册器绑定表 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\lua_bindings.csv` / `.json` / `.md` | `libSandboxGame.dll` `0x16c63a0–0x16d6e53` 区段 **2007 对**（去重 1732 名） |
| ICM/自定义模型注册对 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\icm_regs.json` | **1292 项** `[name, rva]`（`ImportCustomModel(Mgr)`/`CustomModel`/`FullyCustomModel` 等，含 `0x17e8xxx–0x17ebxxx` 段） |
| 自定义 opcode 映射 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\lua_opmap_full.json`（旧版 `lua_opmap.json`） | 已用外部 `lua51_copy.dll` `loadstring` 离线校准 **81 项**：修正旧表错误（`66=CALL`、`63=UCLO`、`64=FNEW`、`68=CALLT`、`67=CALLM`、`14=ISF`、`15=IST`、`11=ISEQP` 等） |
| 干净反汇编器（带寄存器追踪） | `D:\Project\MIINIWORLD\MINIWORLDMCP\tools\lj_dis_clean.py` | 用**外部** `lua51_copy.dll` 离线跑 `jit.util`（严禁在游戏进程内 `luaL_newstate`），自动追踪 KSTR/GGET/TGETS/CAT/FNEW 寄存器并直接打印 `CALL 方法(实参...)`。注意 `funcbc` 高位置返回 `cdata` 须 `tonumber`；`CALLC?`（op65 或跨块指令）按上下文忽略 |
| MRM 方法映射与干净反汇编 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\mrm_methods_clean.txt` | `UGCMapResourceMgr` 全 77 方法名 → `main.pXX` → `UGCMapResourceMgr.lua:行号` 映射（方法绑定在 main 表 `FNEW` + `TSETS`），含 `EncryptFile`/`ReadContent`/`ReadResourceContent`/`ImportZipFileTo`/`GetDirByType` 干净反汇编 |
| `UGCMapResource` 关键方法反汇编 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\luascript_ugc_resource_UGCMapResource_key.clean.txt` | `AddNewResource`（317–537，`main.p40`）、`ImportResBase`（310–315）等干净反汇编 |
| `UGCMapResourceImport` 反汇编 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\luascript_ugc_resource_UGCMapResourceImport_key.clean.txt` | `PrepareImportTask`（47–68，`main.p12`）与 `ImportModel`（250–286，`main.p24`） |
| 导出函数总映射 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\exports_map.json` | **58 个 DLL / 116,580 个导出函数** 名称 → RVA 锚点 |
| 方块内核虚表映射 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\blockop_vt1_map.json`、`blockop_vt2_map.json`、`blockop_op_vt_map.json` | BlockOperation 139 槽映射（配套 `docs/blockop_re.md`） |
| ScriptBridge / World 槽映射 | `runtime\sb_slots.json`、`sbb_slots.json`、`mwp_slots.json`、`mwp_deep.json`（均在 `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\` 下） | ScriptBridge / Block / MainWorldProxy 原生槽位语义 |
| SDK 虚表跨版本映射 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\sdk_verify_report.json` | DumpSDK RTTI 类跨版本匹配与槽位漂移报告（配套 `%TEMP%\dumpsdk\MiniWorld_SDK_*.h` 10 个头文件） |
| 官方内置 MCP 工具表 | `D:\Project\MIINIWORLD\MINIWORLDMCP\runtime\lua_mcp_res_tools.json` | 48 个官方 MCP Lua 模块与资源工具 `.run` 清单（`ResourceAssetTools` 4 个实测可用） |
| PE 交叉引用扫描器 | `D:\Project\MIINIWORLD\MINIWORLDMCP\tools\pe_xref.py` | 原 `xref_fast.py`（正则极速扫 `.text` LEA 字符串引用 + CALL 目标 + `.pdata` 函数边界） |
| C++ bin 离线反汇编器 | `C:\Users\www\AppData\Roaming\miniworddata112\route_c_test\dis_live.py` | 对已 dump 的 `*.bin` 离线展开（注意内置 `BASE` 配旧进程 `rdata_full_live.bin`，纯代码可用 DLL capstone 直接按 RVA 读，如本轮离线展开 `0x1a70eb0`） |
| 已有 Lua/C++ dump 库 | `C:\Users\www\AppData\Roaming\miniworddata112\route_c_test\luac\*.luac` / `*.dis.txt`；`route_c_test\*.bin` / `*.asm` | 大量已 dump 的 `.luac` 与 C++ 函数汇编（`impl_za.bin.asm` 等），**先查再用** |

### 4.2 核心领域映射表（速查）

1. **LuaJIT 自定义 FR2 双槽帧调用 ABI（已用 raw word 验证）**
   - `CALL`（op=66）：`A`=函数所在寄存器；`R[A+1]` 为保留间隔槽；**实参在 `R[A+2] .. R[A+C]`**（冒号方法调用时 `R[A+2]` = `self`）；**返回值 `B-1` 个写入 `R[A] .. R[A+B-2]`**。
   - `CALLT`（op=68）尾调用、`CALLM`（op=67）、`UCLO`（op=63，`R[A]` 起上值，跳至 `pc+(D-32768)`）、`JMP`（op=88，跳至 `pc+(D-32768)`）。
   - `KSTR`/`GGET`/`TDUP`/`FNEW` 常量索引在 `D`；`TGETS`/`TSETS`/`GGET`/`GSET` 字段名在 `C`（`K[k] = ju.funck(f, -(k+1))`）；`KPRI` `D`：`0=nil, 1=false, 2=true`。

2. **`UgcAssetType` → 目录 / resType / 模型串前缀映射**

| `UgcAssetType` | 值 | `GetDirByType(assetType)`（地图编辑态） | 模型串（`LoadResourceLibModel_UGC`） |
|---|---|---|---|
| `OMOD` | 1 | `data/w<mapid>/ugc/scene/assets/omod/` | `"UGCOmod_" .. res.id` |
| `OBJ` | 2 | `data/w31024076992189/ugc/scene/assets/obj/` | `"UGCObj_" .. res.id` |
| `FCM` / `CM` | 3 / 4 | `.../custommodel/` | 走 CustomModel 通道 |
| `TEXTURE` | 5 | `data/ugc/resource/assets/pic/` | 贴图 |
| `PREFAB` | 7 | prefab 目录 | prefab |
| `ENGINE_PREFAB` | 10 | engine prefab 目录 | `"UGCPackage_" .. res.id`（无云版本时） |
| `GAMEOBJECT` | 16 | `data/w<mapid>/ugc/scene/assets/` | `"UGCGameObject_" .. res.id` 或 `"importmodel_" .. res.id` |
| `ENVSET` | 17 | `.../assets/envset/` | 环境配置 |
| `BINJSON_CONFIG` | 103 | 配置 | `ReadDesc` 特例：`name="resourceList.data"`，栈 5 传 zip 完整路径 |

3. **`ZipAssets` 栈参数与目录映射**（绑定 `0x1764590` → impl `sub_0x1a81c70`，RVA 相对 `libSandboxGame.dll`）
   - 栈 1 `self`（`UgcAssetMgr` userdata/表）；栈 2 `jsonMeta`（字符串 → impl `rdx`/`rdi`）；栈 3 `fileName`（**含 `.uasset` 扩展名**，如 `"s_xxx.uasset"` → `r8`/`rbx`）；栈 4 `dir`（**以 `/` 结尾** → `r9`/`rsi`）；栈 5 `iszip` 布尔（`[rbp+0xe0]`）；栈 6 `extra`（字符串引用，传 `""`）。
   - 返回 `(bool ok, string outPath)`，成功时 `outPath == dir .. fileName`。
   - 内部流程：先检查 `<dir>temp/<fileName>` **必须存在**（否则立刻返回 `false`）→ 若 `iszip ~= false` 则用内置密码解压 `<dir>temp/<fileName>` 到 `<dir>temp/` 并删除该暂存 zip（解压失败返回 `false`）→ 把 `jsonMeta` 写入 **`<dir>temp/desc.json`** → 调 `sub_0x2e4dc60`（密码由 `sub_0x2e4cf70` 构造）把 **`<dir>temp/` 目录下的内容（非外层子目录！）** 压缩加密成 `<dir><fileName>.temp` → 改名为 `<dir><fileName>` 并清理 `temp/`。
   - 产物验证：zip local header `50 4b 03 04 14 00 03 00 08 00`（flags=`0x0003`，ZipCrypto 加密 + deflate method 8），`desc.json` 位于 zip 根目录，与官方 `data/w31024076992189/resourceList.data` 头格式一致。注意裸 `g_DevEncrypt:zipStdioDir2File` 产的是**未加密** zip（加密标志不同，且传 `true` 返回 `1` 失败）；`g_DevEncrypt` userdata 单例才是真 self（`DevEncrypt` 全局普通表只是方法副本，`DevEncrypt:` 冒号调用报错）。

4. **`mrm:EncryptFile` 参数 → `desc.json` 字段映射**（`UGCMapResourceMgr.lua:637..659`）
   - 签名：`EncryptFile(self, resId, dir, fileName, iszip, assetType, name, desc, width, height, alpha)`。
   - `desc.json` JSON 字段：`id=resId`, `name`, `desc`, `type=assetType`, `owner=AccountManager:getUin()`, `author=AccountManager:getNickName()`, `cver=GetClientInfo():clientVersion()`, `mapid=UGCGetInst("UGCMgr"):GetCurOwid()`, `cTime=os.time()`, `width`, `height`, `alpha`。

5. **`curMap:AddNewResource` 的 `info` 字段映射**（`UGCMapResource.lua:317..537`）
   - `srcMd5`（经 `IsArt(assetType)` 过滤后 `SetMD5`）、`desc`（`SetDesc`；TEXTURE 且有 `width` 时自动拼尺寸文案）、`fileSize`（`SetFileSize`）、`duration`、`fileType`（`SetFileType`）、`prefabType`（仅 `PREFAB`）、`httpVersion`、`sandboxID`（优先调 `SetServerId` 并强制 `httpVersion=3`）、`serverId`（`SetServerId`）、`createTime`（默认 `os.time()`）、`firstClassId`（`tonumber`）、`status`（`SetStatus`）、`uploadVersion`（`tonumber`）、`editInfo`、`author`、`folderIndex`（`SetFolderIdx`）、`name`（`SetName`）、`noRefreshResource`、`needReloadRes`。
   - 分支：`info.needUpload == false` → `RefreshCenterData` + `self:Save()`（本地持久化 `resourceList.data`），**完全跳过** `UGCResourceServer:UploadResource`；`true` 才走云上传并 `SetIsUploading(true)`。

6. **`ReadDesc` / `ReadContent` / ICM 其它函数联系补充**
   - `UgcAssetMgr:ReadDesc`：绑定 RVA `0x175b300` → impl `sub_0x1a70eb0`。栈 1 `self`、栈 2 string `fileName`（`rdi`）、栈 3 number `assetType`（`r8d`，`0x67`=103 特判 `resourceList.data`）、栈 4 string（impl `rbp` 输出串引用）、栈 5 string `path/dir`（`rsi`）。`ReadDesc("resourceList.data", 103, "", "data/w31024076992189/resourceList.data")` 实测返回 `(true, true, descJson)`；普通 `assetType` 走 `[this+0x378]` 原生资产表查询（`sub_0x2e3cf30`），未挂载原生包时返回 `(false, "")`。
   - `UgcAssetMgr:ReadContent`：绑定 RVA `0x175af10` → impl `sub_0x1a70960`（Lua 调用实参形态 `(resId, assetType, path)`）。
   - ICM `checkModelLegitimacy`：绑定 RVA `0x17e8910` → impl `sub_0x247ce30`，为比对 `.icm` `authUin` 与当前玩家 UIN 的作者归属校验。ICM zip 内部读的是 `body.omod`/`hand.omod`/`g_DiffuseTex` 等**角色部件**（非普通场景静态 OBJ/OMOD 通道），不要再拿 ICM 部件通道硬套场景静态模型。
   - 高危红线：`sandbox` GM 命令（分发器 `sub_0x2b1bea0`/`sub_0x2b22a90`，`std::function` Execute 包装 `sub_0x2b1e080`，签名 `(this, tl::optional<std::string>* out, const std::vector<std::string>* args)`，`args[0]="sandbox"`, `args[1]=子命令`）。`MakeAssetPacket` 生成的测试 `.assetpacket` 缺 sandbox version，**调 `sandbox LoadAssetPacket <file> 0` 会直接 `0xC0000005` 使游戏崩溃**（样本已隔离到 `route_c_test/sample_packets/`）。

7. **桥与登录 API 契约**
   - 桥配置：`runtime/native_bridge.json` 与 `%LOCALAPPDATA%\MiniWorldMCP\native_bridge.json`（端口 7801）。
   - Python 调用：`from minworld_mcp import native_bridge as nb` → `nb.lua(code, timeout_ms=1200, http_timeout=4.8)`（用仓库 `.venv/Scripts/python.exe` 运行；系统 Python 缺 `win32api`，离线 capstone 脚本用系统 `python`）。
   - 登录：`LoginManager:InterruptPrivatePolicyCheck()` → `GetInst("MiniUIManager"):GetUI("login_homepageAutoGen").ctrl:Btn_into_loginClick()`；进图：`WorldArchiveMgr:requestEnterWorld(worldId)` 后轮询 `IsUGCEditMode()` 且 `UGCGetInst("UGCMapResourceMgr"):GetCurMap() ~= nil`。

### 4.3 离线转换器与测试样本路径

- 转换器 exe：`C:\Users\www\AppData\Roaming\miniworddata112\data\ugc\tools\ModelImport\ModelImportExe.exe`
- 已验证 ini 参数：`C:\Users\www\AppData\Roaming\miniworddata112\route_c_test\mt0_obj\ini_obj_fwd.json`（外层键 `ModelImportSetting`：`modelType:0, exportAsJson:false, importPath, exportPath, fileHash, settingPath, forceNegativeZ:false, meshReadable:true, scaleFactor:1.0, skeletonPath:"", m_MeshCompression:0`）
- 转换产物目录：`...\route_c_test\mt0_obj\out\`（`Model\crate_default.mesh` 1616B、`crate.importer` 776B、`crate_diffuse.png` 2566B）
- `.importer` 二进制结构（⚠️ 已修正：字符串间夹杂非字符串二进制字段，不是纯字符串序列）：精确 `len@` 偏移为 **12(mesh), 116(png), 220(crate_root), 292(default), 364(mesh2), 492(crate_mat), 568(png2)**，其中 `112` 处的 `u32 1` 不是字符串长度（旧扫描法把它误判为 len=1 字符串导致 684B 文件全错位）。改写只能按这些定点 `len@` 替换并原样保留 GAP 段。**OBJ 场景通道不用 `.importer`**。

### 4.4 历史路线 C 打通位置索引（防止遗忘重查）

- 历史会话记录（只读检索）：`C:\Users\www\.workbuddy\projects\c-Users-www-WorkBuddy-2026-12-31-01-10-25\f50e2179-f9a5-4012-9def-714670aad7b1.jsonl`
  - `@13710` 附近：离线 `ModelImportExe` `modelType=0` 转换打通（0.8s 出 `.mesh`/`.importer`/`.png`）。
  - `@14486` 附近：`ZipAssets` 出包打通（当时因文件放在 `temp/<子目录>/` 多了一层目录）。
  - `@14661–14673`：`LoadResourceLibModel_UGC` 模型串前缀规则与 `AddNewResource(needUpload=false)` 本地保存分支确认。
- 既有文档：`docs/native_bridge.md`（§3.14 模型导入 profile 演进）、`docs/blockop_re.md`、`docs/sandbox_lua_api.md`、`docs/longevity.md`。

---

## 5. 路线 C 收尾状态与后续可选方向

1. **OBJ 场景模型主链已闭环（Stage 1–5 中 OBJ 链全部 verified）**：纯 API 导入、挂载验证、逆序恢复、本地资源清理均已通过活体端到端验证，并接入 MCP（历史曾 86 → 88；2027-01-01 架构收敛后为 **37** 个纯 API 工具，入口 `mw_model_import` / `mw_model_local_remove`）。
2. **测试残留已全部清理**：
   - 地图 OBJ 资源表 `GetInfosByAssetType(2)` 已为空（测试前基线也是 0 个 OBJ），`curMap:Save()` 已持久化，离线解密 `resourceList.data` 确认不含任何测试 lid。
   - `obj/` 下测试 `.uasset` 全部清除（含孤儿 `9320`），`_rc_scratch/`、`obj/temp`、`omod/temp` 及历史测试 `.icm`（`rc_p1.icm`、`rc_p2.icm`、`strD_val.icm`、空 key `.icm`）均已**移入隔离目录** `route_c_test/quarantine_route_c_<ts>/`（可追溯恢复，未硬删）。
   - `data/sandbox/download/` 下剩余文件均为游戏自身的 sha256 命名下载缓存（非本次测试产物），按个人文件安全纪律保留未动。宿主模型保持 `skin_259`（`custom=false, submesh=3, matcount=3`）。
3. **后续可选扩展（不阻塞路线 C OBJ 主链，按需推进）**：
   - OMOD（`assetType=1`，`GetModelZipFileResType` 认根目录 `body.omod`）包格式来源与 `ModelImportExe modelType=0` `.mesh/.importer` 产物的真实归宿（避免把 `.mesh` 塞 OBJ 包）。
   - 视觉渲染截图：第一人称下宿主主模型不在镜头内，且 HUD 菜单面板遮挡右侧；后续可用 `GameCamera:setCameraMode` 第三人称或已验证场景生物/装饰物实体（非 `ObjType.Empty` 空壳）截一张带贴图箱子的直观画面。
   - 任务 #43（云端 `UploadFileV3` 审核模型 `importmodel_s_601249875678605317` 复测）已被本地路线 C 替代，仅作云端链对照保留。
   - 未决未知项 `U-RC-03`（`ReadDesc` 通用分支对未挂载原生包返回 false 的精确参数语义）保留开放，仅作参考资料（OBJ 挂载无需走 `ReadDesc`）。

---

## 6. 安全红线汇总（每次会话必须遵守）

- 严禁在游戏进程内 FFI 调用 `lua51.dll` 的 `luaL_newstate` / `luaL_openlibs`。
- 严禁通过桥 `/callv`（worker 线程）直接创建引擎 GameObject 或盲调未确认签名的 C++ 方法。
- 严禁调用 `sandbox LoadAssetPacket` 加载测试 `.assetpacket`（已实测 `0xC0000005` 崩溃退出）。
- 严禁对 `_G` 做触发 `__index` 的深扫。
- 地图 `assets/*/temp/` 残留损坏小 `.uasset` 会导致进图崩溃：进图前检查清理（`session_bootstrap.py` 已内置自动隔离）。

---

## 进展流水（追加式）

<!-- APPEND_PROGRESS_LOG_BELOW -->

### 2027-01-03 00:20:40 — ROUTE-ENGINE-2: 阶段1补齐（coordinate_probe 16ms / bridge_recover 60.2s 真机实证）+ 阶段3双源终结（capability_index 编译 master_index 视图）+ record_resolution L2 回写钩子

coordinate_probe 配方（玩家坐标+朝向投影计算，16ms completed）；bridge_recover 配方（真实恢复场景 60.2s completed 实证）；master_index 12 条目；build_capability_index 新增 §2.5 资产知识视图（从 master_index 编译生成，手写 LuaAPI 行移除——master_index 为唯一权威）；asset_router.record_resolution（L2 走通链路草稿回写，2 次重复提示固化）；pytest 297 passed + sentinel all_green 11 verified。
- 新增/更新证据 ID：`EV-ROUTE-ENGINE-2`


### 2027-01-03 00:13:07 — ROUTE-ENGINE: 三层路由引擎落地（L1 程序快路径 167ms 实证 / L2 升级契约 / L3 回写自增长）

master asset table 五域分片（lua_api/official_tools/native_slots/re_anchors/secrets，secrets 不入 git）；asset_router：意图标签→配方→probe TTL 缓存→precondition 校验（brief.map_state 程序断言）→执行→postcondition 断言，escalate 四级（capability_gap/version_drift/precondition_failed/confirm_required），pipeline 组合器（from_step 输出线程化+并发），意图习得 intent_log（2 次重复提示固化），L3 register 回写；drift_sentinel：全配方 L0 probe 健康报告，漂移自动标 drifted，恢复自动 re-verified（自愈闭环实战验证：6 条误标条目自动恢复）；配方契约：RECIPE 声明 intent_tags/capability_boundary/preconditions/postconditions/version_probe/confirm_required；首个配方 map_create_insert（创建→进图→route C 导入→玩家周边插模→sub==1 断言）+ scene_tree_ops（官方工具面全链）；mw_route_exec MCP 工具暴露（T1 执行通道，T0 brief 不变，47 工具一致性与 live server 校验通过）；真机 L1 实证：scene_tree_ops 167ms completed 全链零 LLM 参与（此前手动 6 轮调用）。
- 新增/更新证据 ID：`EV-ROUTE-ENGINE-1`


### 2027-01-02 21:12:04 — EV-T1-CANVAS: t1 图插模压测 5/5 全绿 + 幽灵问题澄清（延迟销毁，存档无污染）

t1 创造图 canvas1(31032666926781) 5 轮插入-验证-销毁压测 5/5 verified（首冷 1079ms 含模型解析，热路径 36-43ms 单事务零重试）；GO:Destroy 后瞬时 GetGameObject 仍命中=异步释放，2s 后 5/5 全部清除（运行时层无残留）；canvas1 存档 chunk 扫描无 s_77 引用、m0/m1 空=本会话未触发存档写入；对照 t0 生存图 probe 同资源同姿势 sub=3 回退=worldtype 决定插模支持；CC0 AvatarSample_F（VRM→GLB→OBJ 19086 顶点/27002 三角形/16 图图集）route C 导入 3.6s，uasset 绝对路径预热 zipType=2，跨图挂载成功。
- 新增/更新证据 ID：`EV-T1-CANVAS-1`


### 2027-01-02 21:03:35 — EV-MAP-CREATE/EV-UGC3-TOOLS: 地图创建与进入 API 标定 + 官方 UGC3 编辑器 MCP 工具面直调全链 6/6

大厅态 pcall 错误试探标定 WorldArchiveMgr:requestCreateWorldNotEnter(self, num1, str_name, num3, num4, num5)，实测 (0,"probe",0,0,0) 创建 31028371959485 成功（列表 27→28，worldtype=0）；requestEnterWorld(self, worldid[, bool]) 单参进图成功（FPS 230.5 生存开局，进图后自动生成 ugc/scene 结构=UGC3 目录层）；官方编辑器 MCP 工具面 118 工具直调通道打通：ToolRegistry:GetInst().tools[name].run(args) 绕过 7800 HTTP；ping→init_session(owid=1528213181)→create_prefab(s_7726193473184247485_9274)→list_nodes→add_node→set_transform→remove_node(confirm 门) 全链 6/6；场景树=prefab 数据层（data/w<uin>/scenetree/prefab），remove_node 落盘可靠 = §6.24 GO:Destroy 幽灵的根源解法；架构区分：prefab 数据层 vs 运行时 GO 实例层，模型挂载应迁移至 prefab 层 + place_blueprint（106 官方蓝图）。
- 新增/更新证据 ID：`EV-MAP-CREATE-1`


### 2027-01-02 20:28:49 — EV-CRASH-DIAG

用户手动拉起进图崩溃（Launch.log 0xC0000005 ACCESS_VIOLATION ×多次 + 0xC000042C / 0xE24C4A02）根因定位：实验地图 w31024076992189 的 chunk 存档 a-1_-1.a 内嵌 s_7726156605184978621_9323 引用——坐标插模验证对象被写入地图存档，GO:Destroy 只删逻辑对象不落盘删除（渲染幽灵，§6.24 遗留），3 轮验证累积 4 个幽灵 actor；进图重建这些幽灵触发访问违例。处置：完整备份（141 文件/13.96MB 逐字节核对一致）到 runtime/backup/w31024076992189_20270102_202623 后，原目录改名隔离为 w31024076992189_quarantine_20270102_202623（可逆，未删除任何文件）。验证：隔离后 API 登录进干净地图 46408649846461 成功（FPS 224，无崩溃，大厅地图列表 28→27 张）。结论：崩溃源在地图数据而非游戏程序文件——重装游戏不会清理 AppData 地图数据，治不了本因；版本通用性演练应走 tools/version_rebase.py（11 锚点）而非重装。
- 新增/更新证据 ID：


### 2027-01-02 19:34:48 — EV-API-LOGIN-LOOP

重复登录进图+快速坐标插模稳定性验证 3/3 全绿：boot_ms [32477,31762,31980] mean 32073；insert_wall_ms [13.54,19.35,23.79] mean 18.9（Lua 侧 ~2ms）；每轮 sub=1/fin=true/贴图正常。新发现并修复：①冷启动登录重试门槛 30s→8s（54.2s→31.7s）；②brief.map_state 进图瞬间超时改 2 次重试；③坐标对象挂载必须走 Model 包装层 cmp:SetCustomModel(true)+cmp:SetModel，裸 smc:SetModel 冷缓存回退 sub=3；④进程重启重置 objid 分配器 + GO:Destroy 渲染幽灵 → 同 id 复用导致 sub=3 持续失败，每轮哨兵推进 id 后 3/3 全绿。⚠️ 遗留：GO:Destroy 只删逻辑 GameObject，渲染 Shino 仍累积（真正幽灵模型），候选 ClientActor.RemoveActorBody 未标定严禁盲调。
- 新增/更新证据 ID：


### 2027-01-02 19:02:38 — EV-VIS-SCALE + EV-COORD-PLACE

「透明空气」根因=官方 OBJ 单位尺度：1 方块=100 模型单位（EV-VIS-SCALE 实证：离线解密 22 个官方 Mod OBJ .uasset，坐标范围 0..100 量级；A/B 立方体 2 单位不可见→100 单位可见，排除 alpha/绕序/file_type/登记问题，Status=91+isLocal 为正常态）。model_tools.py 增加 UNITS_PER_BLOCK=100.0，target_height=2.0 现输出 height_units=200。EV-COORD-PLACE：坐标放置链路打通——GameObjectService:CreatePrefabInstObject(prefab, world_id, x_gameplay, y, z, true) 单次 Lua 事务内 smc:SetIsEnable(true)+smc:SetModel(UGCObj_...) 即得世界坐标实例（返回 objid，actor pos=游戏坐标×100）；实测 gameplay(-6,7,-2) 挂载新尺度 Shino：sub=1/fin=true，第三人称截图可见（shot_1798887566874.png），销毁差分（shot_1798887721112.png）确证视觉归属；注意 SetIsEnable(false) 不隐藏该类实例，隐藏/删除须 Destroy。EV-BOOT-FAST：消除两类误导性长等待——ensure_bridge_on_pid 遇 HELPER_NOT_RUNNING 立即 fail-fast（原 94s 空转）；端口 reachable 时不再重复注入（原 63.5s 8s×4 重注）；ensure_injected 增 ready(lua_state) 区分注入成功与业务就绪，删除死参数 trigger_state/假字段 triggered_state_probe（7800 兜底从未实现）；ensure_logged_in_map world_id 缺省时从 game_data_dir 最新 w<id> 目录自动推断；brief 新增 map_state 段（in_map/world_id，防 lua_state=true 假就绪误导）；click_at normalized 坐标范围校验 + 最小化几何(-32000)与 UIPI 拦截分开报错。纯 API 登录+进图全程 11.5s（world_id 推断=31024076992189，Btn_into_loginClick + requestEnterWorld，零 UI 点击）。全套 pytest 286 passed, 1 skipped。
- 新增/更新证据 ID：


### 2027-01-02 18:04:35 — EV-PROPOSE-TEMPLATE + EV-ANIME-IMPORT：propose 默认模板优先；开源二次元角色 CC0 模型端到端导入挂载成功

① 用户拍板暂时 template_skeleton 优先：plan_student.propose 默认后端改为 template（MW_PROPOSE_BACKEND=template/auto，零权重不加载 npz，via=template_skeleton；失败回退学生；student 可强制原 cache_skeleton/distilled_student 路径）；提案登记与反馈闭环保留；info() 增 propose_backend。相关测试显式设 student 后端保留学生路径覆盖；nl_bench10 复跑 10/10（mean_propose 12.3ms）。② 为了让开源二次元 GLB/VRM 角色可导入，修了两处通用缺陷：model_tools.glb_to_obj_and_png 顶点紧凑化（VRoid 角色 707k→22.8k 顶点，obj 54MB→3.3MB）与多材质单贴图图集 UV 重映射（17 材质贴图拼 1020×816 图集，支持平铺/边界 1.0）；route_c_local.import_obj_local 中文名称 Lua 注入改 ensure_ascii=False（旧转 \uXXXX 导致 Lua invalid escape sequence 报错）。③ 真机端到端：OpenGameArt 'VRoid Studio CC0 models' 的 Sendagaya Shino（CC0，VRM 0.x 14.8MB）→ .glb → mw_model_import(name='二次元少女 Shino', target_height=2.0) 5.4s 成功：logic_id s_7726148066789994173_9317，model_str UGCObj_s_7726148066789994173_9317，uasset=[body.obj,body.png,desc.json] zip_type=2，offline_verified=true，uploaded=false，ui_clicks_used=0，mount.verified=true，final_stat={custom:true,finished:true,matcount:1,submesh:1}；asset_registry count=2 新条目 confidence=verified_geometry。④ 测试：全套 284 passed 1 skipped；capability_index --check True。
- 新增/更新证据 ID：


### 2027-01-02 17:34:24 — EV-NL-BENCH + EV-ABLATE：10 条中文建房基准全绿 + 模板骨架≡学生骨架 490/490（学生=查表器实证）

① NL 基准（tools/nl_bench10.json，10 条中文指令覆盖 8 类型）+ tools/eval_nl_bench10.py：parse_request 10/10 精确等于期望描述符、propose 10/10 通过 validate_ops+dry_run，mean_parse 0.70ms / mean_propose 34.1ms。② 消融：plan_student 新增零权重 template_skeleton(task)（与 tokens_to_skeleton(greedy_decode(task)) 逐节点同构，8 类型，count/类型非法 loudly raise）；tools/eval_ablation_template.py 在 plans_dataset.jsonl 480 + nl_bench10 10 = 490 条上：骨架全等 490/490（0 mismatch），模板计划 validate+dry_run 490/490 有效；student_decode mean 1.77ms vs template 0.0088ms（约 200×）。结论：该封闭分布上学生网络可被确定性模板 100% 等价替换，学生角色降级为分布漂移探针/反馈闭环，非主链必需；确定性层才是 agent 性能主导。③ tests/test_ablation_nl_bench.py 新增 15 用例；全套 281 passed 1 skipped；capability_index --check True。
- 新增/更新证据 ID：


### 2027-01-02 17:27:30 — EV-NL-PARSE：中文意图正规化基线（mw_plan_student mode=parse/ask）——不引外部模型补齐自然语言→描述符层

背景：用户定调不引入外部 LLM/llama.cpp；冷考显示考生天然用中文与口语键（steps/step_gap），此前只能自己翻译成封闭词表 params。交付确定性规则基线（零模型、零外部依赖）：新模块 minworld_mcp/nl_parse.py `parse_request(text, params, task_type)`：8 类型中文关键词识别（阶梯/外壳/清理/实心/平台/塔/柱阵/墙，顺序敏感）、坐标三元组（(x,y,z) 或 x=/y=/z=）、dims 三元组 NxNxN / 平台 NxN、命名参数（长/高/厚/间隔/间距/步长/根数等，含量词前置 N级/N根/N个）、axis（沿 x 轴 / x 方向 / 东西南北）、blockid（方块 410 / 410 方块 / 材料）；别名键归一（steps→count/step_gap→gap/...）；最终必须过 plan_student._validate_task 严格校验，缺参/识别不出一律 loudly ValueError（不补默认值）。接线：mw_plan_student 新增 `text` 参数与 mode=parse（返回 task 描述符）/ mode=ask（parse→propose 一步出 Plan IR）；解析失败错误码 PARSE_FAILED + hint。测试：tests/test_nl_parse.py 14 用例（8 类型、终考原话回归、别名归一、缺参/缺 axis/无法识别 loudly、server parse/ask 端到端）；全套 **266 passed 1 skipped**；capability_index 刷新（46 工具，--check True）。
- 新增/更新证据 ID：`EV-NL-PARSE`


### 2027-01-02 17:18:45 — EV-STUDENT-RETRAIN：现有 numpy plan 学生用最新修正数据集重训交付（val_exact=1.000）

用户定调：不引入外部 LLM/llama.cpp（性能增益有限），尽快把现有专用学生（numpy 前向 plan 学生）训练交付。执行：用最新修正数据集（480 样本 445/35，含 pillar_row bbox 修正、shell_box shaped verify、确定性 scene_commit name）在 ai_pytorch venv 重训 torch seq2seq（345,245 参数，400ep，64.3s，CUDA）→ 产出 runtime/training/plan_student.npz + student_vocab.json，**val_exact_match=1.000**（ep80 起稳定 1.000）。验证：tests/test_plan_student.py + test_stair_validate.py 30 passed；全套 252 passed 1 skipped；plan_cache 以 npz 内容哈希失效（重训后自动重建）。用户澄清：「幽灵模型」= 游戏侧建模任务（与 AI 模型重名，非本议题）；「特异学生模型」= 现有 plan 学生交付。下一步待用户给幽灵模型（建模）需求细节。
- 新增/更新证据 ID：`EV-STUDENT-RETRAIN`


### 2027-01-02 17:05:46 — EV-TAB2-RERUN（U-TAB2-04 复跑）+ EV-TAB2-DET（scene_commit name 跨进程确定性修复）

1) U-TAB2-04 复跑（新规范 TEACHER_SPEC/_schema_doc + 修正金标：pillar dims、shell_box shaped 不影响 88 任务集）重建 88 任务/16 提示词并重标（A1..A8/B1..B8，全部 done，176/176 行无缺失重复）：**A 决策 75.0% / exact 34.1%（agree 50%/50%，perturb 100%/18%）；B 决策 100% / exact 100%（agree、perturb 全 100%）；双组 struct 100% / valid 100%**。对照旧结果（归档 runtime/eval/teacher_ab_full_oldgold/）：A 81%/39%，B 93%/85%。解读：spec 澄清 + 金标修正没有让无范例 A 更一致（75/34 vs 81/39，波动属教师判定非确定性/风格偏好，上轮方差已证）；B 100% exact 的关键原因是 exemplars 含同任务 plan_cache 骨架（source=plan_cache 命中自身 task，源 `exemplars.for_task`）——本质是强提示下复现，而非独立泛化；production 形态（propose 附 exemplars）下稳定满分。2) EV-TAB2-DET（新 bug）：`scene_commit` name 用了内置 `hash((ttype, params))`——Python 每进程随机盐（PYTHONHASHSEED）→ 同一 task 跨进程 propose 出不同 name → **plan_id 漂移** → plan_done 幂等账本跨进程失效、教师金标/评测不可复现。修复：改 sha1(json.dumps([ttype, p], sort_keys=True))[:8] 取 16 进制模 1000 命名；新增 test_scene_commit_name_deterministic_across_processes（subprocess 不同 PYTHONHASHSEED 断言同 name）。全套 252 passed 1 skipped；capability_index --check True。
- 新增/更新证据 ID：`EV-TAB2-RERUN`, `EV-TAB2-DET`
- 解决未知项：`U-TAB2-04`


### 2027-01-02 16:55:51 — EV-TAB2-SHELLBOX + EV-TAB2-FINDINGS-2 + EV-TAB-SPEC：shell_box 补样挖出空心盒 verify 实心语义 bug，教师规范 schema 动态对齐

1) EV-TAB-SPEC：教师可见 `TEACHER_SPEC` 静态文案曾与真实 params 漂移（写 size_x/dims/axis/dir/thickness 等实际不存在的键）→ 改为由 `plan_student._TASK_PARAM_KEYS` 动态生成（`_schema_doc` + `_TYPE_SEMANTICS`），杜绝再漂移；注意：EV-TAB-2 的 88 任务主结果采集于旧 spec（caveat，列 U-TAB2-04 待复跑确认）。2) U-TAB2-01 shell_box 补样（EV-TAB2-SHELLBOX）：8 地块 8 条 shell_box（dx/dy/dz/blockid 逐块变化），4 agree/4 perturb，BATCH=4 → A1,A2,B1,B2 四实例。旧金标下：A 决策 50% / exact 0%（8/8 revise），B 决策 100% / exact 75%；归档 runtime/eval/teacher_ab_shellbox_oldgold/。3) EV-TAB2-FINDINGS-2（教师审出的真 bug）：`_SHAPED_TYPES` 只含 pillar_row/stair_row，shell_box 不在 → 空心盒 bbox 内部空腔被实心语义判为失配（与 EV-SEM-V2 stair_row 同病）；且 shell_box 的 6 个壳面在棱角重叠，expect_count 不能用 sum(dims 乘积)（高估）→ 新增 `_union_voxels(fills)` 算并集体素。修复：`_SHAPED_TYPES` 加 shell_box + expect_count=_union_voxels + rate 体积感知（vol≤512→1.0）；`gen_plan_dataset.py::tpl_shell_box` 同步（allow_empty+expect_count=vol-(dx-2)(dy-2)(dz-2)，rate 体积感知）；固定 seed 重生成 datasets（480 行中 60 条 shell_box verify 字段变化；任务/骨架 tokens 不变 → npz 不重训）；新增测试 test_shell_box_verify_uses_shaped_semantics_with_union_count；全套 251 passed 1 skipped。4) 用修正金标重建 prompts 重标（4 实例）：A 决策 100% / exact 75%（2 条失配仅风格：fill 缺 id + 缺 scene_commit）；B 决策 100% / exact 100%（8/8）。结论：金标修对后无范例教师也能 100% 判对（exact 75%），范例增益（B exact 100%）还在。5) 用户迁移决策（2027-01-02）：迁移到 llama.cpp 核心改造 + Vulkan 通用加速（面向多环境分发）；微调定位=用户机可训练；LLM 首层=自然语言→任务描述符（而非先替换骨架生成器）。
- 新增/更新证据 ID：`EV-TAB-SPEC`, `EV-TAB2-SHELLBOX`, `EV-TAB2-FINDINGS-2`
- 解决未知项：`U-TAB2-01`


### 2027-01-02 16:31:40 — EV-TAB2-FINDINGS：教师 A/B 失配深挖审出学生金标 pillar_row verify 跨距几何 bug 并修正

对 EV-TAB-2 的 13 条 B 组 style_or_verify 失配做字段级 diff（教师 plan vs 学生金标 gold）后得到三类真实差异：(1) **pillar_row verify bbox 跨距 bug（已修）**：B17/B38（count=3 gap=2 h=3）教师 dims=[5,3,1]、学生金标 [6,3,1]——compose_plan 曾硬编码 `gap*count` 多出 1 列空列（正确 = (count-1)*gap+1，与 fills 几何及 stair_row 的 _bbox 一致）；gen_plan_dataset.py pillar 模板同病。已同步修两处并用固定 seed 重生成 datasets（480 行仅 60 条 pillar_row verify dims 变化，任务采样与骨架 tokens 全同 → npz 无需重训），新增回归 test_pillar_row_verify_bbox_span_is_count_minus_1_gap_plus_1（8 passed）；(2) **小体积非 shaped 类型 verify sample_rate 过低（未修，待决策 U-TAB2-03）**：tower(vol=4) rate=0.02 → _exec_verify samples=max(1,int(0.08))=1、step=4 → 只查底部 1 格；B 组教师给 1.0。shaped 类型已有「vol≤512→1.0」体积感知但未推广，统一会改变行为与验证成本（上限 64 回读），交用户决策；(3) 教师 plan 偶省 block_fill 的 id 字段 → plan_id 必不同，归 style_or_verify 合理。
- 新增/更新证据 ID：`EV-TAB2-FINDINGS`


### 2027-01-02 16:26:46 — EV-STAIR-VALIDATE + EV-TAB-2：学生提案校验三件套 + 教师 A/B 扩样（88 任务 + 重复采样方差）

1) EV-STAIR-VALIDATE（终考 stair_row 单柱根因）：考生传自然语言键 steps/step_gap 被静默忽略，网络缺 count/gap 特征且 height 恰是 tower 合法键 → 退化输出 tower 单柱。修复三件套：(a) `_validate_task(task)`（8 类型 allowed/required 表 + `_KEY_ALIAS_HINTS` 迁移提示 + cleanup_region 容忍 blockid）；(b) `compose_plan` 骨架护栏：类型-骨架混入前置护栏 + stair_row `step_n != count` / pillar_n 非 0 loudly raise（count=8 贪心解码 9 个 step 实锤），pillar_row 对称；(c) `plan_cache.drop_skeleton(task)` 单条删除 + propose 缓存命中但组合失败时自愈清除，缓存写移到组合成功后。新增 tests/test_stair_validate.py 7 用例；全套 249 passed 1 skipped；capability_index --check True。2) EV-TAB-2 教师 A/B 扩样（全 88 任务）：8 地块 `_plot(i, Random(20270102))`，类型分布 tower 32 / wall 16 / cleanup 8 / platform 8 / pillar_row 8 / stair_row 8 / box_fill 8；类型内交替 flavor（agree 44 / perturb 44）；A 组=仅题面（~7-8KB），B 组=题面+范例（~22-24KB）；BATCH=11 → 16 个盲测教师实例（A1..A8/B1..B8）。金标=学生 propose 输出；失配分类 style_or_verify / geometry / invalid_plan。结果：A 决策 80.7% / exact 38.6%（agree 61.4, perturb 15.9）；B 决策 93.2% / exact 85.2%（agree 86.4, perturb 84.1）；两组 struct 100% / valid 100%；失配 100% 为 style_or_verify（A 54 / B 13），零几何失配、零非法 plan；B 失配集中 tower（6.6/32）与 pillar_row（0.75）。3) 重复采样方差（轮1 vs 轮2，旧 16 任务 8 实例重跑，输出 runtime/eval/teacher_ab_repeat2/outputs/）：A exact 一致 78.6% / 决策 85.7%（r1 7%→r2 29%，flips 3）；B exact 一致 71.4% / 决策 92.9%（r1 93%→r2 64%，both_exact 64.3%，flips 4 含 tower agree accept→revise）。结论：子智能体教师判定存在非确定性，方差估计不可省；B 决策更稳但精确输出波动更大。已知缺口：_plot 任务 shell_box 0 条（教师金标未覆盖该类型）；方差 n=14（2 条 missing/id 不匹配）；跨模型多样性未做。
- 新增/更新证据 ID：`EV-STAIR-VALIDATE`, `EV-TAB-2`


### 2027-01-02 15:51:28 — EV-AUDIT-FIX：外部审查 20 条清单验证与 P0-P3 修复（session_bootstrap 必炸×2 / 账本污染 / 空壳 wrapper / stub 现场保全 / 幂等落盘）

外部审查提出约 20 条问题（高/中/低分级），逐条读码验证：18 条属实无冤枉，1 条（stub XMM6-15）方向对但真正缺口是 ABI 不保护的 volatile XMM0-5，其余为优化建议。P0：session_bootstrap window_pump_alive 误用 kernel32 调 user32 导出（诊断分支必 AttributeError 且无 try）改 _USER+try 防御；ensure_bridge_on_pid 直接 nh.inject（NOT_ADMIN 必败）改走 nb.ensure_injected 提权助手路径。P1：plans.execute 学习账本改 per-op 独立计时（原累计值污染成本模型）；OP_SPECS model_import target dict→str（与 model_quick 签名对齐，消除双门死锁）；mw_official_tool 空壳补回实现（native_ops.dispatch official_tool，真机冒烟 ok 返回真实资源列表）。P2：线程劫持 stub 补 XMM0-15 全现场保存/恢复（movdqu disp32 编码）+ 释放改 RIP 轮询就绪（连续 4 次不在页内，15s 超时不释放）；_DONE 幂等账本落盘 plan_done.json（24h TTL+500 上限，重启可断点续跑）；_safe_call 错误分类（领域异常透传/参数类 INVALID_PARAMS/其余 INTERNAL_ERROR retryable）。P3：world_id 硬编码移除改 config（缺省 loudly 拒绝）；_quarantine 走 game_data_dir；删 _inject_via_window_hook 死代码；审计 >5MB 轮转；登录间隔注释对齐 30s；_parse_hwnd 多形态兼容。242 passed 1 skipped（+10 用例）；capability index --check True。
- 新增/更新证据 ID：


### 2027-01-02 15:29:54 — EV-EXAM-3 终考满分 + EV-BRIEF-HANG 挂死根因修复（四轮考试闭环）

【终考（第四轮冷 agent 考试）满分 3/3】overall=True：stair_ok/wall_cleaned/no_stray 全 True；16 调用中语义层 8 次（brief 1 + plan_student 3 + plan 4），门控拦截 2 次全部正确转向，错误仅 3 个预期项（2 SEMANTIC_LAYER_REQUIRED + 1 OPS_EMPTY）。【四轮考试曲线】EXAM-1: 2/3、10m14s、56 调用、发现率 0% → EXAM-2(hint 修复): 2/3、2m04s、10 调用、效率 5.6x 但发现率仍 0%（hint 对有能力 agent 无转化力）→ EXAM-3(强门控 SEMANTIC_LAYER_REQUIRED _SEMANTIC_GATE_MIN=8): 3/3、语义层 10 次 → 终考(bug 修复后): 3/3、语义层 8 次、审计干净。结论：建议(hint)无转化力，拒绝+精确指引(强门控)立竿见影；发现率修复三件套=hint+build_semantics+强门控。【EV-BRIEF-HANG 根因修复】考生两轮报 mw_brief 挂 5-8 分钟而审计 207ms ok=True 的矛盾解开：build_semantics 的 params 表放了 21 处裸 type 对象（"blockid": int 类本身），_respond 的 json.dumps(default=str) 只兜底 text 预览，FastMCP 对 structuredContent 走 pydantic 严格序列化 → PydanticSerializationError 被响应任务吞掉 → JSON-RPC 响应从未写出 → 客户端无限挂起（服务端审计却 ok）。修复：①brief.py 21 处 type 对象改字符串 'int'；②server.py _respond 加 _sanitize_json 深度清洗防御层（任何工具返回非 JSON 原生叶子自动转 str/type.__name__，彻底消除该故障面）；③tests/test_brief_serialize.py 4 回归用例。验证：raw stdio 诊断 mw_ping 51ms / mw_brief 270ms 完整 14.5KB 响应（修复前 NO RESP 无限挂）；mcp_client.py 全链 9.5s（含启动）。232 passed 1 skipped。诊断装置 tools/diag_brief_hang.py + diag_size_scan.py（32KB 大响应均秒回，排除 payload 大小假设）。
- 新增/更新证据 ID：


### 2027-01-02 14:36:16 — EV-EXAM-2 冷 agent 复考：hint 修复让效率提升 5.6×（10m14s/56 调用→2m04s/10 调用、零错误），但语义层发现率仍 0%——柔性引导对有能力 agent 无转化力

复考（同任务书同红线）：效率大幅改善——调用 56→10、时长 10m14s→2m04s、错误 4→0（批量验证内建使回读仅 6 次 vs 首轮 43 次串行）；墙建清零失误、零周边损伤。但语义层发现率仍 0%：考生看到 mw_ping 与 mw_block_place_blocks 响应中的 next hint 后仍然原语手摆，阶梯语义再次走样（对角 3 块 vs 金标实心柱 6 块，3/6）。结论：hint=建议，有能力 agent 在原语足以完成其理解的任务时会无视建议——发现率问题需要在「决策时刻」介入（批量放置响应内嵌规范化形状语义）或结构性解法（语义层成为最低阻力路径）。阶梯语义歧义本身是产品级决策点：规范化语义（实心柱）vs 字面读法（踏步块）需用户拍板介入方式。
- 新增/更新证据 ID：


### 2027-01-02 14:10:26 — EV-EXAM-1 冷 agent 考试基线：任务得分 2/3（墙建清完美/阶梯语义走样），语义层发现率 0%——冷 agent 完全绕过 mw_plan_student/mw_brief

设计：全新上下文子智能体，仅给中性 MCP stdio 客户端（tools/mcp_client.py，新增）+ 自然语言目标（建墙+3级阶梯+只清墙留阶梯+确认），红线=禁读仓库文档/禁求助。评分=设备真值（tools/grade_cold_exam.py）+审计日志取证。耗时 10m14s。结果：①墙 24 格建+清+回读全对，零周边损伤（no_stray）——操作性任务冷 agent 完全能干；②阶梯 3/6 格：把「3 级阶梯级间隔 1 格」解读为对角单块（40,7,40)/(41,8,40)/(42,9,40)——语义上可辩护的自然语言歧义，金标 stair_row 实心柱语义藏在 mw_plan_student 的封闭词表里，考生从未发现；③语义层发现率 0%：56 次调用中 mw_plan_student/mw_plan/mw_brief 均为 0 次——直接用原语 mw_block_place_blocks手摆，整个学生/级联/验证栈对冷 agent 不可见；④效率：77% 调用（43 次）是串行单格 mw_block_get 回读（批量验证通道未被发现）；⑤confirm 门控有效：4 次报错全是 CONFIRM_REQUIRED/INVALID_PARAMS，agent 自行恢复。修复排序（对应缺口②）：①mw_ping/mw_game_state 类 T0 高频入口响应加 hint 字段指向 mw_brief 与mw_plan_student（建造任务优先走语义层）；②mw_block_get docstring/next 指向批量回读；③任务描述符映射（自然语言→8 类封闭词表）应通过工具表面暴露而非藏在 docstring。
- 新增/更新证据 ID：


### 2027-01-02 13:52:13 — EV-FBAUTO-1 反馈自动化：mw_plan(execute) 服务端自动捕获 accepted/verified，agent 零手动反馈闭环（+9 用例，219 passed）

缺口①（反馈闭环靠 agent 自觉）修复：plan_student.auto_capture(plan_id, exec_results) 在 mw_plan execute 成功后由服务端调用——执行 plan_id 命中学生提案→accepted=True；命中已登记 teacher_plan→教师修订被执行只补 verified（决策归 agent）；verified 从执行结果的 verify_blocks op 回读推导（全 ok→True/失败→False/无 verify op→None 不虚构）。幂等去重：提案状态 auto_complete 标记（exec_plan_id+verified），重复捕获与携带无新信息的手动反馈均 dedup 跳过——绝不双计奖励污染 LinUCB；verified 有新值时允许覆盖（agent 手动补充真值仍兼容）。响应附 auto_feedback 字段；非提案计划响应保持干净。生产语义澄清：propose 只登记学生草案，教师修订版要么经阶段1 teacher_plan 登记要么不匹配——匹配到提案即草案原样执行是正确语义。测试 9 用例（草稿/去重/手动去重/手动补充/教师修订路径/无 verify None/no-match/server 接线×2）。工具数不变 46。
- 新增/更新证据 ID：


### 2027-01-02 13:03:11 — EV-TAB-1 教师标注一致性真 A/B 试点：范例把精确 agr 7%→93%、决策正确 50%→100%（14 任务双盲双条件）

教师=全新上下文子智能体（8 实例并行，无本会话历史、不知组合引擎实现，唯一上下文=生产级 op 语义文档+任务+草稿[+范例]）——真盲测，对应生产现实（级联教师本就是 agent 级模型）。任务=14 个（7 类型覆盖，agree 7：草稿=金标理想 accept；perturb 7：dims[1] 单点扰动理想 revise 修正回金标）。金标=学生组合输出。结果：A 无范例——决策正确 50%（agree 全军覆没 0%，全部把正确草稿画蛇添足 revise：改 verify 语义/补 sample_rate/增删 op），精确 agr 仅 7%；B 带范例——决策正确 100%、精确 agr 93%（唯一失配 B14 perturb wall 修正正确但补了 1 个 op），结构一致双条件均 100%（几何都会写对，差异全在风格/验证语义）。公平性：42 条范例 0 条与金标 plan_id 相同（无抄答案），10 条同形状异 origin——提升来自跨平移风格泛化。生产推论：①teacher_exemplars 附带机制被数据证实（propose teacher_direct 自动附带已是现行实现）；②奖励表洞察——无范例教师的风格性修订吃 -1 奖励是假阴性信号源，范例对齐消除之，LinUCB 信号更干净；③shaped verify（allow_empty/expect_count）是教师最容易写错的点，范例把它教对了。局限如实：n=14 试点、每条件单采样（无重复方差估计）、教师与金标同模型家族（不同上下文实例）。云端 LLM 备选路径已开通（wbapp_7knRVZ1Xn8XGGwdJEjVzA0）但 SDK 仅 JS+authenticated 模式，对本地 Python 评测脚本不适用；子智能体方案零额外成本且生态效度更高。
- 新增/更新证据 ID：


### 2027-01-02 04:04:27 — EV-LUA-WRITE RU-LUA-SETBLOCK-EX 完全解决：world_userdata 获取配方 + setBlockEx 签名实机三段实证（写/读/清全通过）

纯内省证据链（零盲调）：①string.dump(Block.GetBlockID/DestroyBlock) 常量串还原调用序列（GetWorldById/World/Service/getBlockID/destroyBlockEx）②debug hook 捕获 svc:GetBlockID 真实执行——GetWorldById 接收者=luascript.ugc.framework.services.World 服务模块（反查 package.loaded 确认），worldId 传 nil 取当前世界，返回 tolua userdata ③获取配方落地：local w = package.loaded['luascript.ugc.framework.services.World']:GetWorldById()。签名实证：World.setBlockEx(w, 605, 6, 20, 6, 0) → ret=true，实例读/服务读双源回读均 605；清理写 0 回读 0；face 0-5 合法（普通方块 dir 恒 0）。实例只读 w:getBlockID(x,y,z) 与服务读跨源一致。微步策略救崩溃窗口：Stage1 仅获取→Stage2 只读→Stage3 写入，每次 health 确认。崩溃 #4（诚实记录）：上一会话 Stage2 同时调了 tolua 大写类方法 w:GetBlockId 疑似诱因（本次小写 getBlockID 安全通过，大写变体未复现前按禁用处理）。残留项全清：RU-SLOT85-UNLOADED-CHUNK + RU-LUA-SETBLOCK-EX 均 ✅。途中游戏崩溃一次（无事件日志，非标准崩溃），v2.7.8 恢复链 11s 全自动闭环再次验证。潜在后续（未实施）：stdlib 可选新增 lua_setBlockEx 低延迟写路径（单格写比 slot85 批量接口更贴近引擎原生，但需先评估与 slot85 的权威性/一致性，当前主链仍以 slot85 为准）。
- 新增/更新证据 ID：


### 2027-01-02 03:53:06 — EV-BRIDGE-278 桥 v2.7.8：窗口枚举取消面积硬否决——最小化状态下首次建 hook/重选窗成功，冷启动 bootstrap 全程最小化 11s 零 nowindow

v2.7.8 改动：enum_windows_cb 取消 area>200x200 硬过滤（IsWindowVisible 保留，面积仅作排序键，Lua 线程归属 +1e12 仍主导 score_of）；BRIDGE_VERSION 2.7.8；clang++ 重编译（sha256 020a8dd1fc01c2f1）。根因修正（对 EV-RECOVER-1 归因的收紧）：最小化本身不影响已建立 hook 的编组（受控实验实证：hook 存活时最小化态 lua+player op 全通）——失效条件仅为「首次建 hook/重选窗恰逢窗口最小化」（03:25:06-03:32:50 8 分钟编组全死的真因）。终极验证：重启游戏→注入前最小化窗口→bootstrap 冷启动全程最小化完成 （hook 直接建于最小化窗口 hwnd=0x740978，登录点击 0.2s/进图 11.0s，logs nowindow=0，ui_timeouts=0）。附带收益：nowindow 自愈（native_ops.dispatch）降级为纯保险层，正常路径不再触发。v2.7.7→2.7.8 引用同步：brief/server/README/capability_index/native_bridge.md。210 passed/1 skipped，46 工具。
- 新增/更新证据 ID：


### 2027-01-02 03:41:52 — EV-RECOVER-1 崩溃恢复链路闭环：nowindow 根因（最小化窗口面积<200x200 被桥枚举拒绝）+ 自愈重试 + mw_session_bootstrap 工具化（44→46 计数真实 46）+ 超时收紧

实验 B 闭环：slot85 写未加载区块=静默丢弃（逐格 ret=0、done=尝试数/failed=失败数、传输 ok=True 不代表成功），传送加载后回读仍 0 证明不排队不物化；已加载后重写 done=2,failed=0 回读精确。实践规则固化注册表。事故崩溃 #3：盲调 World.BindWorldPtr(0xe5bff760)（未确认签名+裸数字）致游戏崩溃——注册表如实记录，教训=T3 级探测也必须先静态/内省取证。本次「进游戏按钮卡死」排查结论：①游戏未崩（进程/桥全活）②根因=窗口最小化（iconic，GetWindowRect 面积 160x27<200x200）→ 桥 enum_windows_cb 拒绝 → UI 线程编组 nowindow → player 等 op 全部失败，看起来像死机；③注入助手启动≠会话恢复——登录/进图自动化（session_bootstrap）需单独驱动，游戏停在登录屏是正常等待而非卡死。三项修复：①native_ops.dispatch nowindow 自愈（restore_game_window 一次+重试一次，实证最小化态 player_pos 自动恢复成功）②新工具 mw_session_bootstrap（T0，45→46）：单命令恢复链 launch→inject→login→enter_map，硬超时 150/60/60s，五类结构化错误（LAUNCH_TIMEOUT/BRIDGE_NOT_READY/LOGIN_TIMEOUT/MAP_ENTER_TIMEOUT/UI_THREAD_BLOCKED）+phases 返回决策层——「等待过长无法返回决策层」的诉求由此闭环（机制本就存在，缺的是 MCP 工具化入口）③bootstrap 超时 240/90/90→150/60/60。恢复实测：注入→登录 4.6s→进图 3.5s 全自动 ~10s。210 passed/1 skipped。
- 新增/更新证据 ID：


### 2027-01-02 03:13:08 — EV-CACHE-3 教师 few-shot 范例库（exemplars.py 双源合并）+ 四项热路径性能修复（缓存命中 propose 4ms→0.98ms）

教师读缓存落地：minworld_mcp/exemplars.py 合并双源——replay 真值对（完整金标 plan，信任加权 +1.0，runtime/training/replay_buffer.jsonl 实测 9 条 6 student_verified+3 teacher_revision）+ plan_cache 骨架（put_skeleton 现存 example_task）；plan_cache.task_similarity 确定性相似度（类型 2.0 + 键 Jaccard + blockid 0.5 + 数值接近度，零 embedding）。消费入口：①propose 响应在 router=teacher_direct 时自动附 teacher_exemplars(k=2) ②mw_plan_student mode=exemplars 显式查询（45 工具数不变）。性能修复（全部 cProfile 实证）：①route_learner._parse_ledger 账本解析指纹缓存（原每次 suggest 全量重解析 ~1.7ms，stats/suggest_for_recent 同步收敛）②plan_student._load_proposal 倒序早退（原全量正向扫描 512KB）③_remember_proposal 持久追加句柄（原每次 propose 重开文件 1.7ms）④replay._load_buffer 指纹缓存（原教师范例查询每次全量重读）。缓存命中 propose 均值 4ms→0.98ms（相对最初 19-27ms 累计 ~20-27×）。210 passed / 1 skipped（+13）。
- 新增/更新证据 ID：


### 2027-01-02 02:58:23 — EV-CACHE-2 plan_cache 形状键缓存落地 + 通用路由拟合缓存性能修复（propose 19-27ms→4ms）

按既定形态实现 minworld_mcp/plan_cache.py：内存热层+runtime/plan_cache.json 原子持久层（mtime 跨进程感知）；propose 形状键快路径（命中复用骨架重组，via=cache_skeleton）；学生重训（npz sha256 指纹）整表失效；version_rebase verdict≠no_module_change 钩子整表失效；缓存命中奖励归 ledger-only 臂 cache_hit（cascade_select 永不推荐，防污染 student/teacher 臂）。brief.routing 与 mw_plan_student info 透传缓存账本。剖析副产品：propose 瓶颈其实是 dry_run→suggest 每次重跑 120 轮 SGD（43ms）而非前向（25ms）——route_learner 增 _fit_logistic_cached（账本指纹 mtime_ns+size 失效键）。实测：全暖态 propose 均值 4.02ms（5-7×）；W1 缓存服务率 100%、W3 86.7%、W2 31.7%；第二进程冷启动即全缓存命中（跨会话预热验证）。197 passed / 1 skipped。
- 新增/更新证据 ID：


### 2027-01-02 02:39:45 — EV-CACHE-1 缓存命中率实测：形状键 60.1% 混合命中，骨架一致+平移等价全 1.0

tools/eval_cache_hitrate.py 三负载族回放（W1 村庄程序化建造 108 / W2 探索式 60 / W3 修复重做 30）驱动真实学生前向：精确键命中率 W1 7.4% / W2 0% / W3 60%（重试语义）；形状键（剥 origin）命中率 81.5% / 8.3% / 86.7%，三族加权 60.1%。全部形状命中上骨架一致 1.0 + 平移等价 1.0 → 同形状任务的网络骨架与 origin 无关，形状键缓存语义精确成立（可跳过前向，复用骨架重组，无需平移换算）。结论：精确键缓存只对重试场景有效；形状键缓存是主价值（程序化建造负载下约 6 成推理/教师调用可省）；落地形态 = plan_cache.py（内存热层 + runtime/plan_cache.jsonl 持久层）+ propose 形状键快路径，缓存命中在 LinUCB 独立记账，version_rebase verdict≠no_module_change 时失效。
- 新增/更新证据 ID：


### 2027-01-02 02:16:29 — 语义面扩展 v2：8 类任务词表 + 级联维度漂移遗忘 + verify_blocks 形状化验证（EV-SEM-V2）

学生词表 5->8 任务类型（+box_fill/tower/stair_row），token 26->29，数据集 480，重训 59.5s val_exact=1.000；480/480 numpy 前向与金标逐字段一致。级联特征 7->10 维 -> select 检测陈旧维度臂自动遗忘（vocab_drift 事件持久化，教师臂回探索）。重大修复：verify_blocks 形状化语义（allow_empty+expect_count）——旧实心语义把阶梯/柱阵 bbox 合法空格判成失配，真机 stair_row 写入全成功却收假 -1.0 奖励（污染级联训练信号）；修复后 occupied 精确校验，纠正性反馈 +1.0。rate 体积感知（<=512 全量精确，>512 抽样查异料）。另观测：幂等重放使完全相同的清理计划被跳过（差异化 op 绕过）。真机：tower + stair_row 端到端全绿，清理 0 失配。185 passed 1 skipped（+6 用例）。
- 新增/更新证据 ID：`EV-SEM-V2`


### 2027-01-02 02:00:40 — S2 联动落地：version_rebase x 级联路由（cascade_decay: alpha 提升 + A/b 状态衰减）

评测 S2 观测落地为自动钩子：tools/version_rebase.py 在 verdict != no_module_change 时自动调 route_learner.cascade_decay(factor=0.3, alpha_boost=2.0)：A/b 按 factor 缩放（正定性保持，A^-1 变大 -> 教师臂探索红利 sqrt(x^T A^-1 x) 自动回升，不硬重置不丢形状），n 同步衰减，alpha=min(alpha*2, 0.6)；样本 <10 只提 alpha；last_rebase 事件持久化并经 brief.routing.cascade 透传。route_learner 纯 stdlib，system python 可安全执行；联动失败 try/except 只记录绝不阻塞重算。语义约定：例行同版本重算（no_module_change）不触发衰减，只有模块哈希真变（版本更新）才衰减。eval_cascade_stream --decay-at-swap 生产语义修正（decay 模式 alpha 写入状态不被 override 屏蔽）；实测 S2 n=200：alpha=0.05+decay 教师调用率 0.005->0.175（35x）agreement +5pp；alpha=0.3+decay agreement 0.96->0.97 mean_reward 0.69->0.75。180 passed 1 skipped（+5 decay 用例）；capability_index --check True。
- 新增/更新证据 ID：`EV-S2-DECAY`


### 2027-01-02 01:53:31 — D2 ③④落地：replay buffer 缓冲触发重训 + 流族评测 Pareto（EV-REPLAY-EVAL-D2）

③minworld_mcp/replay.py：教师修订/验证通过的学生提案回流训练金标（封闭词表 loudly 拒绝坏数据），RETRIGGER_N=20 缓冲触发 retrain_hint（离线重训，MCP 零 torch），train_plan_proposer --replay 按 replay:base<=0.5 混合回放防遗忘；verified=None 不经环境终审绝不入 buffer。④tools/eval_cascade_stream.py：S1/S2/S3 三流族驱动真实 cascade LinUCB+奖励表，扫 (alpha,tau) 输出 (teacher_call_rate, agreement) Pareto 到 runtime/eval/cascade_pareto.json。关键观测：S2 漂移流 alpha=0.3/tau=0.25 以 41% 教师调用率把 agreement 0.75->0.95；小 alpha 塌缩回纯学生——version_rebase 事件应触发 alpha 提升/路由状态衰减（留待接入）；tau 只缩放奖励不进 select 探索红利（与论文 tau 直控路由的差异已记录）。修复 _remember_feedback_state 覆盖丢失 plan 字段（replay 钩子拿 None）。真机闭环：propose->platform 3x3 execute->verify 0 失配->反馈 0->+1.0->student_verified 入 buffer。175 passed 1 skipped（+8 用例）；capability_index --check True。
- 新增/更新证据 ID：`EV-REPLAY-EVAL-D2`


### 2027-01-02 01:43:18 — D2 修订版落地：级联路由 LinUCB（探索加权修正）+ 反馈 schema v2（方法论 arXiv:2612.45373）

按论文 Hua & Artzi (Cornell) adaptive cascade 方法论完成两条改进：①route_learner 新增两臂 LinUCB 决策层（student_first/teacher_direct），7 维任务特征，纯 python 逆矩阵，状态持久化 cascade_router.json；移植探索加权修正——红利只给可观察奖励的 teacher_direct 臂（学生臂恒 0），冷启动教师臂 bonus=α 天然先探索教师；propose 响应带 router 建议，mw_brief.routing.cascade 报告。②plan_student 反馈 schema v2：两阶段（决策 accepted+teacher_plan → 验证 verified 二次调用，提案登记自动合并）；奖励表对齐论文并做真值增强（student_first verified ±1，论文此臂恒 0——我们独有的 verify_blocks 环境终审）；agr=plan 哈希精确比对（优于论文 NL 比对）；τ 旋钮默认 0.5；奖励实时喂 cascade LinUCB，故障不阻塞业务。修复 LinUCB update() 矩阵未写回 self.A 的局部变量陷阱（学生获胜测试抓出）。真机闭环：propose(router 冷启动 teacher_direct) → platform 3x3 execute → 回读 9/9 → 两阶段反馈 0→+1.0 → cascade 收回流 → 清理 0 失配，全程 8.9s。167 passed 1 skipped（新增 15 用例）；capability_index --check True。
- 新增/更新证据 ID：`EV-CASCADE-D2`


### 2027-01-02 01:15:36 — D1 蒸馏学生 plan 提案者落地（torch 训练 → npz → numpy 服务层 → MCP 接入）

seq2seq 学生（MLP 编码器+GRU 解码器，34.4 万参数，26 token 封闭词表）在 RTX 5060 训练 400ep 约 36s，val 精确匹配 1.000；服务层 minworld_mcp/plan_student.py 纯 numpy 前向（零 torch）+确定性组合引擎（骨架填槽：壳体拓扑/包围盒/pillar 按序偏移），全量 300 样本提案与金标逐字段一致；mw_plan_student 接入（44→45 工具），mode=propose/feedback/stats/info，提案绝不执行（gate=execution_requires_mw_plan_confirm），云端确认结果经 mode=feedback 回流 runtime/student_feedback.jsonl（接受率=真指标，真机首条 1.0）。真机端到端：propose 18.7ms → wall 4x2 执行 → 全量回读 8/8 匹配 → 清理 8/8 空，全程 4.7s。修复三坑：numpy 编码器末层误加 tanh、MAX_LEN=44 截断 pillar_row count=8（假阳性 eval）、greedy_decode 漏输出投影。152 passed 1 skipped；capability_index --check True。
- 新增/更新证据 ID：`EV-STUDENT-D1`


### 2027-01-02 00:45:27 — Plan IR 执行引擎 + D0 蒸馏数据集（mw_plan 落地，llama.cpp/Vulkan 模式映射）

mw_plan（mode=validate/dry_run/execute）：封闭词表 6 op 校验、block_fill 展开+相邻写块合并（≤20000/批）、route_learner 经验选后端、成本干跑（RTT 11.2ms 基准）、幂等重放断点续跑、写操作 confirm 门控。D0 数据集生成器（5 模板×60=300 样本零自然语言+vocab.json 学生词表）。蒸馏三铁律定案：API 事实进注册表不进权重/数值代码填槽/特异性靠封闭词表。真机发现并修复：slot85 写 ok 判定必须看 done/failed 计数（verify_blocks 首次抓出远端坐标 failed=1+回读4095 的历史盲区——已加载区块端到端全绿）。
- 新增/更新证据 ID：`EV-PLAN-IR-D0`


### 2027-01-02 00:09:24 — 学习型路由核心 route_learner：经验账本 + 三段学习阶梯 + 递归上卷

MoE router 从静态表升级为学习体：每次工具调用自动写 routing_experience.jsonl（intent/route/成败/耗时/批量）；三段阶梯（冷启动静态表 → Beta 频带臂 UCB1 → ≥50 样本纯 python logistic 上下文模型，特征 [1,log1p(n),bridge_online]，退化臂 Beta 外推打标）；brief.routing 新增 suggestions（仅真实分叉 intent）与 experience 统计；子 intent 递归上卷父 intent；真机账本自动积累 16 样本。神经网络（numpy MLP）升级路径文档化，留待数千样本；明确路由推理微秒级、禁 GPU/Vulkan。
- 新增/更新证据 ID：`EV-ROUTE-LEARNER`


### 2027-01-01 23:52:45 — MoE/Strata 路由机制落地：三维路由表 + 实测基准 + brief.routing 自检

三维判据（性能强度×危险度×版本抗性）取代强弱二元路由。真机基准：HTTP 往返 11.2ms；C++ 槽85 批量写 1000 块 31.2ms（31µs/格）；同能力单发 10.4ms/块（334×差距，全在往返）；LuaJIT 纯执行 22ns/op。路由表写入 docs/skills/README.md；brief.py 新增 routing 节（工具调用分布+塌缩信号：同工具 run>15、lua 无 batch），真机自检当场抓到探索期 24 次 lua_exec 无 batch 的退化信号。
- 新增/更新证据 ID：`EV-ROUTING-BENCH`


### 2027-01-01 23:31:02 — b 路线落地：mw_toolset 运行时工具面管理（compact/build/debug/full）

按任务强度动态增删暴露的 MCP 工具：首调快照全部 Tool 对象，apply 幂等全量赋值目标档；compact 档 18 工具+描述压缩，实测 full 7936→1419 描述字符（省 83%），切回 full 逐字还原。mw_toolset/mw_brief 任何档位常驻；未知档位零变更拒绝。已知边界：SDK 不发 list_changed 通知，客户端下次 tools/list 可见。MCP 工具 42→43。
- 新增/更新证据 ID：`EV-TOOLSET-ROUTE-B`


### 2027-01-01 23:23:34 — 类 Skill 分层架构落地（T0 证据包 + T3 深层门控 + 技能库）

T0 决策证据包 mw_brief（聚合桥/游戏/台账/资产/审计/技能七节）；T3 深层原生逃生舱 mw_native_callv（slot 形式优先，RTTI 校验）与 mw_native_probe（probe/objects/logs）强制 confirm+reason 门控（MW_DEEP_NATIVE=0 停用）；技能配方库 docs/skills/（README 分层模型+证据先行纪律 + index.json + 6 配方）；MCP 工具 39→42。证据先行纪律：决策/升级前必调 mw_brief，升级 reason 必须引用证据字段。附带修复 launcher.game_status 重构遗留 _gc NameError（mw_game_status 此前静默失败）。
- 新增/更新证据 ID：`EV-TIER-ARCH-42`


### 2027-01-01 22:25:25 — FGUI 适应性保留为门控应急备选通道（API 失效/超时兜底）

按用户指令把此前删除的 FGUI 自动化能力升级并保留：新模块 minworld_mcp/ui_fallback.py （语义 FGUI 选择器优先 + fill_file_dialog 步骤 + Win32 显式 fallback + Set-of-Mark 截图标注），新增 MCP 工具 mw_ui_tree_probe（只读诊断）与 mw_ui_fallback（写操作，强制 confirm=True + 非空 reason，环境变量 MW_UI_FALLBACK=0 全局停用），以及 adaptive(api_fn, ui_steps, reason, confirm, max_wait_s, bridge) API 先行/超时兜底运行器（API 失败=异常/None/ok=False/超 max_wait_s）。MCP 工具 37→39。验证：pytest 100 passed, 1 skipped；真实游戏只读探测 ui_find text=地图 返回 2 个匹配（含 rect/center/ref/interactive），桥 v2.7.7 lua_tid==hwnd_tid=28548 ui_timeouts=0。
- 新增/更新证据 ID：`EV-UI-FALLBACK-ADAPTIVE`


### 2027-01-01 22:06:27 — 架构收敛：MCP 88→37 纯 API 工具、删除 5 个 UI/云/7800 模块、建成高价值资产册/索引/版本重算工具链

按用户 2027-01-01 指令完成四项交付：① 高价值未公开资产独立成册 docs/high_value_knowledge.md（ZipCrypto 密码 M1N1w;,UGC_aSS5t 及 15 字符 mov dl + lea 't' 构造、官方 OBJ body.obj+body.png 格式、Lua↔C 2007 绑定与自动注册区间定位、FR2 opcode、World:85 等槽位、mrm:EncryptFile/AddNewResource 精确参数）；② 易调用索引 docs/capability_index.md + runtime/capability_index.json，由 tools/build_capability_index.py 从 server.py AST 生成并单测防漂移；③ 物理删除 official_bridge.py / official_mcp.py / importer.py / import_events.py / fgui_client.py 及 4 个专属测试、mw_lua_exec（原 mw_lua_run）默认 MW_7800_FALLBACK 盲发回退、51 个低能/重复/UI/未确认槽位 MCP 工具；模型导入统一为 mw_model_import；④ 版本重算工具 tools/version_rebase.py + 基线 runtime/version_manifest.json + 手册 docs/version_rebase_playbook.md，实测 11 锚点全部 unchanged_at_rva、密码真解密 verified=True、绑定 2007 对 0 增减。验证：pytest 89 passed, 1 skipped；系统 Python capstone 模式测试通过；build_capability_index --check=True；原生桥只读状态 v2.7.7 / lua_state=true / lua_tid==hwnd_tid=28548 / ui_timeouts=0。
- 新增/更新证据 ID：`EV-MCP-PRUNE-37`, `EV-VERSION-REBASE-TOOL`


### 2027-01-01 19:52:05 — 路线 C OBJ 通道全链路打通：原始 body.obj 包真实挂载 submesh=1，纯 API 模块与 MCP 工具上线，测试残留清零

1) 从 22 个官方 Mod OBJ `.uasset` 离线解密实证官方 OBJ 包布局（`body.obj`/`body0.obj` + `body.png`/`body0.png` + `desc.json`，无 `.mesh`/`.importer`），打包 `body.obj`（`o body`+`usemtl body`）+ `body.png` 暂存 zip 经 `PrepareImportTask(2)` → `mrm:EncryptFile` → `curMap:AddNewResource(needUpload=false)`（`fileType=0` 与 `fileType=50` 两组对照）→ `curMap:Save()`。
2) 挂载验证（真实组件表 `cmp`）：`UGCObj_<新lid>` 在两组 `fileType` 下均 8 次连续轮询稳定 **`submesh=1, matcount=1, finished=true`**（crate 立方体正好 1 子网格 1 材质）；与负对照不存在 lid 兜底 `submesh=3`、旧 `.mesh` 包 `submesh=0` 明确区分（`EV-STAGE4-OBJZIP-MOUNT`）。独立空壳测试对象原生 `smc:GetSubmeshNum()` 也返回 1。
3) 查明 `UgcAssetMgr:GetModelZipFileResType` 必须传**完整 OS 路径**（相对 `data/w...` 路径恒返回 `-1`；传完整路径实测我们加密 `.uasset`、官方 `.uasset`、普通 zip 均返回 `2`）。
4) 宿主恢复：逆序法（先 `SetCustomModel(true)`+`SetModel(origModel)` → 等 1.2s → `SetCustomModel(origCustom)`）精确复原到 `skin_259, custom=false, submesh=3, matcount=3, finished=true`（反序会先置 `submesh=1` 卡住，已验证纠正）。
5) `RC-O5` 清理：4 个测试 lid 经 `curMap:RemoveResourceInfo({lid}, false)` + `curMap:Save()` 全部从内存资源表移除且 `.uasset` 被自动删除，离线解密 `resourceList.data` 验证无测试 lid；`_rc_scratch`、临时 `temp` 目录、历史测试 `.icm` 与孤儿包共 11 项移入 `route_c_test/quarantine_route_c_1798803706/`（非硬删）。`data/sandbox/download` 为游戏自带哈希缓存未动。
6) `RC-O6` 封装上线：新增 `minworld_mcp/route_c_local.py`，接入 MCP 工具 `mw_model_import_local_api`、`mw_model_local_remove`（带 `serverId` 非空拒删护栏）与 `mw_model_quick(prefer_local_api=True)`（缓存命中也纯 API 几何验证挂载，绝不静默回退 UI）。工具总数 86 → 88，顺手修正 4 个旧文件硬编码绝对路径使可移植性测试全绿，全量 pytest **129 passed**（含 wheel 隔离构建、stdio MCP 工具集测试），模块活体 E2E 一次通过。
- 新增/更新证据 ID：`EV-STAGE4-OBJZIP-MOUNT`, `EV-GETMODELZIPTYPE-FULLPATH`, `EV-RC05-CLEANUP`, `EV-ROUTE-C-MODULE-E2E`
- 关闭义务：`RC-O4`, `RC-O5`, `RC-O6`
- 解决未知项：`U-RC-01`


### 2027-01-01 19:32:11 — 破译 ZipCrypto 密码与官方 OBJ 包格式；Stage 4 负对照定位 submesh=0 根因

1) 从 `libSandboxGame.dll` `sub_0x2e4cf70` 取得 ZipCrypto 密码 **`M1N1w;,UGC_aSS5t`**，Python `zipfile` `pwd=` 可离线直接解密所有 `.uasset` 与 `resourceList.data`（✅ 实测）。
2) `UgcAssetMgr:GetModelZipFileResType`（`0x1758d00` → `sub_0x1a5c4d0`）：zip 内 `body.omod` → 1（OMOD），`.obj` 条目 → 2（OBJ），否则 `-1`。旧自产 `.mesh` 包四种调用实测均返回 `-1`。
3) 离线解密本机 22 个官方 Mod OBJ `.uasset` 实物：根目录 `body.obj`/`body0.obj`（或 `<name>.obj`）+ `body.png`/`body0.png`/`bodyN_emi.png` 贴图 + `desc.json`（**无 `.importer`/`.mesh`**）。查明 Stage 4 实验 #1 `submesh=0` 根因 = 包格式不符 OBJ 通道约定。
4) Stage 4 实验 #1 负对照基线：宿主 `skin_259` `submesh=3, matcount=3, finished=true`；不存在的 `UGCObj_..._nonexist` 约 0.8s 后回退默认兜底网格 `submesh=3`；旧 `.mesh` 包稳定 `submesh=0, matcount=0`。宿主已恢复 `skin_259`。证据：`runtime/route_c_stage4_mount_test.json`（`EV-STAGE4-EXP1-NEGCTRL`）。
5) 真实组件表获取 `local _, cmp = debug.getupvalue(mc.SetModel, 1)`，指标用 `cmp:IsLoadModelFinished()` / `cmp:GetSubmeshNum()` / `cmp:GetMaterialCount()`。`PrepareImportTask` 入口 `(UGCClassList.UGCMapResourceImport or ClassList.UGCMapResourceImport).instance()`（`_G.UGCMapResourceImport` 是 boolean）；清理 `RemoveResourceInfo` 首参为 id 数组 table。
- 证据 ID：`EV-ZIPCRYPTO-PWD`、`EV-OBJZIP-FORMAT`、`EV-STAGE4-EXP1-NEGCTRL`

### 2027-01-01 19:35 — 初始化进度台账：登录卡点根治 + 打包/注册三环闭合

- 登录 5 分钟根因根治（桥 v2.7.7 + `session_bootstrap.py`），冷启动到地图编辑态实测 45.5s，UI 超时 0 次。
- `ZipAssets` 真实语义修正并经运行时实测：暂存 zip 放 `<dir>temp/<fileName>`，`iszip=true` 自动解压 → 注入 `desc.json` → ZipCrypto 加密重打包 `<dir><fileName>`（flags `0x0003`，与官方一致）。
- `mrm:EncryptFile` 与 `curMap:AddNewResource(needUpload=false)` 纯 API 跑通：本地 OBJ 资源 `s_7725796077040217789_9319` 已入库可查询，未走任何云上传。
- 固化校准 opcode 映射 `runtime/lua_opmap_full.json` 与带符号寄存器追踪的干净反汇编器 `tools/lj_dis_clean.py`，彻底破译自定义 FR2 `CALL` 实参窗口（`R[A+2..A+C]`）。


---

## 类 Skill 分层架构（2027-01-01 起）

- 分层：T0 观测 / T1 主链 API / T2 应急 UI（mw_ui_fallback）/ T3 深层原生（mw_native_callv/mw_native_probe，MW_DEEP_NATIVE=0 可停用）/ T3-offline 离线重算。
- **证据先行纪律**：任何决策/层级升级前必须先调 `mw_brief` 取实际证据；升级 reason 必须引用证据字段；逐级 T0→T1→T2→T3。
- 技能配方库：`docs/skills/`（README=分层模型+纪律，index.json=机器索引，6 个配方：路线C导入/场景提交/登录恢复/UI应急/深层调试/版本重算）。

## 方法论与上下文压缩恢复/定期回看协议（长期纪律，2027-01-01 用户明确要求）

> 目的：即使对话上下文被压缩、甚至完全丢失对话历史，仅凭本文件、`runtime/route_c_progress.json` 与 `docs/function_links_registry.md` 即可恢复**当前进度、已取得的成果（含路径与映射）以及可复用的方法论**。同时避免长会话里「做出了工具/破了格式却只留在临时脚本里」导致的成果遗失。

### A. 突破 / 工具强制落盘规则（当轮完成，不留到下一轮）
1. **凡取得突破、破译文件/协议格式、写出可复用 Python 模块 / Lua 片段 / 反汇编或离线处理工具**，必须在当轮结束前记录：
   - 成果结论 + **精确工具路径 / 证据文件路径**（写绝对路径或仓库根相对路径，严禁只写「那个脚本」）；
   - **映射关系**（如 格式→通道 assetType、函数名→模块 RVA / Lua 行号、错误码→真实根因、组件代理→真实 cmp 的取法），同步写入 `runtime/route_c_progress.json` 的 `key_mappings` 与 `reusable_assets_and_mappings_index`；
   - **函数联系**（若涉及 Lua↔C、C++↔C++、虚表、CLI 参数）必须同时登记 `docs/function_links_registry.md`。
2. **工具优先固化进仓库**：一次性验证脚本放在 `runtime/`（被 `.gitignore` 忽略，换机即丢）；一旦证明可复用（跑通 ≥2 次或构成核心链路），**必须提炼进 `minworld_mcp/` 或 `tools/`（受 git 追踪）**，并在本文件写明模块路径与入口函数签名。
3. **完成里程碑即 `git commit`**（确认 `.gitignore` 例外放行了需要跨机器共享的台账/映射 JSON），避免成果只存在于工作区。

### B. 定期回看节奏（防走回头路、防台账漂移）
- **触发时机**：① 每关闭一个大义务（Obligation）或打通一段链路后；② 连续调试超过约 30–45 分钟或游戏桥 `lua_calls` 增长数万次后；③ 准备转换技术方向 / 开始反汇编一个新模块前；④ 感觉对话已很长、临近上下文压缩时。
- **回看动作（只读核验 + 对账）**：
  1. 重读本文件 §0–§2（分阶段状态）与末尾「进展流水」，确认当前假设不与已 `verified` 结论冲突；
  2. 读 `runtime/route_c_progress.json` 的 `obligations`（别重复做已 `closed` 的义务）、`residual_unknowns` 与 `key_mappings`；
  3. 用 Grep 查 `docs/function_links_registry.md` 与 `runtime/lua_bindings.csv` / `runtime/exact_bindings.json`，确认目标函数是否已有 RVA/签名/dump；
  4. 对账「对话里刚做成但没写进台账的事」与「`runtime/` 下新写但未提炼进仓库的脚本」——发现即补登，形成闭环。

### C. 路线 C 核心方法论速查（压缩后必读，防重犯本次踩过的坑）
1. **先拆官方实物，再猜中间产物**：此前用 `ModelImportExe modelType=0` 的 `.mesh`/`.importer` 塞进 `assetType=2` 包导致 `submesh=0`。正确方法是用已知 ZipCrypto 密码（`M1N1w;,UGC_aSS5t`）离线解开本机官方 Mod `.uasset`，直接观察根目录结构——真相是**原始 `body.obj` + `body.png`（+ `desc.json`）**，OBJ 场景模型通道根本不走 `.mesh`。
2. **SetModel 返回 true ≠ 加载出真实网格**：
   - `GetComponent("Model")` 返回的是 Lua 代理表（不含 `GetSubmeshNum` 等方法）；真实组件表用 `local _, cmp = debug.getupvalue(mc.SetModel, 1)` 取。
   - 必须区分四种基线：初始 `skin_259`（`submesh=3, mat=3, custom=false`）/ 不存在 lid（瞬间 0，约 0.8s 回退**默认兜底网格 `submesh=3, mat=3`**）/ 格式错误包（`submesh=0, mat=0`）/ 真实 OBJ 成功（稳定 `submesh=1, mat=1` 且多轮不回落）。因此判据必须有**多轮轮询稳定 + 防默认兜底网格护栏 + 负对照**。
   - 宿主恢复必须**逆序**：`SetCustomModel(true)` + `SetModel(origModel)` → 延时 ~1.2s → `SetCustomModel(origCustom)`；反序会卡在 `submesh=1`。
3. **包格式三铁律**：
   - `GetModelZipFileResType` 必须传**完整 OS 绝对路径**（正斜杠）；传 stdio 相对路径（`data/w...`）无论 `iszip` 为何恒返回 `-1`（卡在打开 zip 阶段）。
   - `mrm:EncryptFile` 共用 `temp/` 暂存目录，**多任务必须串行**；它返回 `(true, outPath)` 并自动注入 `desc.json`、加密、清理 `temp/`。
   - 本地清理用 `curMap:RemoveResourceInfo({lid}, false)` + `curMap:Save()`（首参是 id 数组 table；会自动删磁盘 `.uasset`），只删 `serverId` 为空的本地资源。
4. **Lua/桥通信防坑清单**：
   - 编码用 `pcall(function() return JSON:encode(v) end)`（**冒号调用**），**禁止把 userdata（Vector3/Model）塞进 table 编码**；Lua 5.1 无 `table.pack`（用 `{n=select('#',...), ...}`）；禁止裸表达式语句 `a and b()`。
   - `PrepareImportTask` 从 `UGCClassList.UGCMapResourceImport.instance()` 取（`_G.UGCMapResourceImport` 是布尔开关）；调用它会重建 `temp/`，所以暂存 zip 要在它之后写。
   - 反汇编离线做（系统 Python 有 capstone，仓库 `.venv` 有 win32api；从 `runtime/` 跑仓库模块要带 `PYTHONPATH=.`）；严禁在游戏进程内 FFI 调 `luaL_newstate`。
   - **含 Markdown 反引号的文本绝不放进 bash 双引号 `python -c "..."`**（bash 会执行反引号命令替换污染文件），一律先写 `.py` 脚本文件再运行。
5. **临时摆拍 vs 几何判据**：`GO:CreateEditEmptyActor()` 创建的空壳对象（`ObjType.Empty`）即使挂载成功也不在画面渲染，但其 `smc:GetSubmeshNum()` 指标可靠；需要视觉截图时应走真实角色第三人称视角并先关闭遮挡菜单面板。用完的测试对象必须 `go:Destroy()` 销毁。

### D. 上下文压缩后的标准恢复步骤（给未来的自己）
1. 读 `docs/capability_index.md`（工具与路径索引）、本文件（§0–§2 状态表 + §C/§E 方法论 + 最后 3 条进展流水）与 `runtime/route_c_progress.json`（`current_focus`、`obligations`、`key_mappings`）。未公开资产细节查 `docs/high_value_knowledge.md`。
2. 查 `docs/function_links_registry.md` 最近新增的节（当前最新到 §6.5）获取函数签名与参数约定。
3. 跑一次只读健康检查（用 `native_bridge.status()` 看 `lua_tid==hwnd_tid`、`ui_timeouts`，用 `route_c_local` 的 `cmp` 读取法确认宿主模型当前是什么，别假设还是 `skin_259`）。
4. 只从未 `closed` 的 obligation / open 的 `residual_unknowns` 继续，**绝不重做已 `verified` 的阶段**。

### E. 架构收敛与抗版本更新速查（2027-01-01 追加）
1. **MCP 主链只保留 37 个纯 API 工具 + 2 个门控应急 FGUI 备选（共 39）**：索引表 `docs/capability_index.md`（生成器 `python tools/build_capability_index.py`，`--check` 校验防过期，单测 `tests/test_capability_index.py` 强制磁盘文件、`server.py` AST 签名与运行时 `_tool_manager` 三者一致）。**切勿复活** `mw_model_import_local_api`（现名 `mw_model_import`）、`mw_lua_run`（现唯一通用入口 `mw_lua_exec(..., confirm=True)`）或 7800 回退；FGUI 已按用户指令改为门控应急备选（`ui_fallback.adaptive()` / `mw_ui_fallback`），同样禁止作为主链恢复。
2. **版本更新一键重算**：用**系统 Python**（有 capstone）跑 `python tools/version_rebase.py rebase`（约 5–7 秒），读 `runtime/version_rebase_report.json` 的 `verdict`：
   - `no_module_change`：直接用，无需改代码；
   - `auto_rebase_ready_review_and_smoke_test`：核对重提的绑定/密码/锚点后 `--apply` / `--update-manifest`，再做只读冒烟；
   - `manual_attention_required`（`signature_drifted` 或多候选）：按 `docs/version_rebase_playbook.md` §4 用字符串 xref（如 `"body.omod"`、`"setBlockEx"`）手工重锚，**绝不盲猜多候选 RVA**。
3. **解释器分工勿混**：系统 `python` 有 capstone（跑 `tools/extract_lua_bindings.py`、`tools/version_rebase.py`、`tools/vtable_disasm.py`），但**无 pytest 无 pywin32**；仓库 `.venv/Scripts/python.exe` 有 pywin32 无 capstone（跑 pytest 与桥调用，pytest 命令前缀 `PYTHONPATH=.`）。
