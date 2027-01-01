# 版本更新快速重算手册（路线 · 方法论 · 工具）

> 写给**游戏客户端版本更新后的下一个 agent**：不要慌，也**不要从头重逆向一遍**。
> 本项目的重算体系建立在「**锚点定位 + 离线自证 + 先只读后写入**」之上：能自动算的工具直接算，算不了的给出精确字符串锚点和离线命令。

---

## 1. 先建立心智模型：版本更新时什么会变、什么不变？

| 资产 | 版本更新后稳定性 | 抗漂移锚点（重算依据） | 重算工具 / 权威文件 |
|---|---|---|---|
| `lua51.dll` / `libtolua.dll` 的 **C API 导出函数** | 地址（RVA）可能变，**导出符号名稳定** | PE 导出表按名字查（`lua_pcall` 等） | `tools/version_rebase.py` 自动重列 |
| Lua↔C **Lua 侧注册名字**（`setBlockEx` 等） | 业务功能名极少改名（改名/删除就是破坏性更新） | 字符串字面量明文 + `.rdata` 搜索 | `lua_bindings.csv` diff（`removed_names` 报警） |
| 巨型 Lua 注册函数区间 | RVA 会变 | 锚点字符串 `"setBlockEx"`（兜底 `"setBlockAll"`）的 `lea` 交叉引用 → `.pdata` 函数边界 | `extract_lua_bindings.py --auto-range` / `version_rebase.py` 自动定位 |
| **ZipCrypto 密码** | 大概率不变，但密码构造函数 RVA 会变；**密码本身若改必须真解密验证** | 连续 `mov dl, imm8` 流式压入指令序列 + 后缀 `lea rdx` | `version_rebase.py` 重提取 + **拿官方 `.uasset` 真 `zipfile` 解密自证** |
| OBJ 包结构约定（`body.obj`/`body.png`/`desc.json`、flags `0x0003`） | 跨版本基本稳定 | **官方最新 `.uasset` 实物样本**（`data/w*/ugc/mods/*/assets/obj/*.uasset`） | 离线解开新版官方样本核对即可（`inspect_encrypted_uasset`） |
| 内部静态函数（`GetModelZipFileResType`、`ZipAssets`、`ParseModelStr` 等） | RVA 几乎必变；函数前几十条指令逻辑常保留 | ① **掩码字节签名**（屏蔽 RIP 相对 disp32 与 call/jmp rel32，全 `.text` 唯一匹配）；② 特征字符串 xref（如 `body.omod`） | `version_rebase.py` 11 个内置锚点自动重定位；失败见 §4 |
| **虚表槽号与槽内函数** | **槽号可能插槽移位、槽内函数 RVA 必变** | RTTI 类名（`World`、`MainWorldProxy`）+ vtable 结构槽数 + 槽函数反汇编特征 | `tools/vtable_disasm.py` + `tools/sdk_verify.py` + `slot_semantics.json`（见 §5） |
| `mw_bridge.dll` 内部 IAT hook / `lua_State` 捕获偏移 | `lua51.dll` 重编即可能失效 | `lua51.dll` SHA256 + 导出符号附近指令模式 | 重编 `mw_bridge.cpp`（见 §6） |
| 自定义 LuaJIT **FR2 opcode 编号**（`CALL`=66 等） | 一般稳定，若官方重排 opcode 则全表失效 | 已知语义的 Lua 源码片段 → `loadstring` 产出的指令序列对照 | 离线外部 `lua51.dll` 副本校准法（见 §7，**严禁在游戏内 FFI**） |

### 方法论三条铁律（防把自己算进沟里）
1. **先离线、后在线；先只读、后写入**。任何写方块、写模型、改内存的动作，都必须等到「离线锚点重算通过 + 在线只读冒烟测试全绿」之后才能做。
2. **只信自证，不信硬匹配数量**。密码重提取不算成功，**用该密码成功解开新版官方 `.uasset` 才算成功**；掩码签名重定位**只有唯一匹配**才自动采纳为 `relocated_unique`，多个候选（`ambiguous_candidates`）或 0 候选（`signature_drifted`）一律报告人工，绝不随便挑一个地址去调。
3. **没变的语义不要重写**。反汇编/探测前**先查** `docs/function_links_registry.md` 与 `docs/high_value_knowledge.md`：如果函数签名只是 RVA 平移、参数压栈序列没变，只更新 RVA 列即可，严禁重复做全量逆向。

---

## 2. 解释器与目录准备（先选对 Python，否则必报 `No module named capstone`）

| 任务类型 | 用哪个解释器 | 原因 |
|---|---|---|
| **离线重算 / 反汇编**（`version_rebase.py`、`extract_lua_bindings.py`、`lj_dis_clean.py`、`vtable_disasm.py`） | **系统 `python`**（已装 capstone 5.x） | 仓库 `.venv` **没装 capstone**（纯 win32 桥客户端环境） |
| **在线桥调用 / 路线 C 导入**（`native_bridge`、`route_c_local`、游戏内 Lua） | **仓库 `./.venv/Scripts/python.exe`**（运行目录 `runtime/` 下脚本时加 `PYTHONPATH=.`） | 装了 `pywin32`（`win32api`/`winops`）等 Windows 依赖 |

游戏目录解析顺序：`--game-dir` 参数 > 环境变量 `MW_GAME_INSTALL_DIR` > Windows 注册表卸载项（查 `DisplayName` 含 `"迷你世界"` 的 `InstallLocation`/`DisplayIcon`，纯 stdlib `winreg`，不需要 `pywin32`）。所以通常不用手填路径。

---

## 3. 一键离线重算（Step 1：最快 10 秒内拿到结论）

在仓库根目录用**系统 Python** 运行：

```bash
python tools/version_rebase.py rebase
```

它会自动完成：
1. 对 7 个核心 DLL/EXE 算 SHA256 并与基线 `runtime/version_manifest.json` 比对（告诉你到底哪几个模块变了）；
2. 校验 11 个高价值内部函数锚点的掩码字节签名：旧 RVA 不匹配时自动在 `.text` 搜索唯一匹配并重定位 `new_rva`；
3. 从新版 `libSandboxGame.dll` 用字节模式重提取 ZipCrypto 密码，并自动找官方最新 Mod `.uasset` 做真解密验证；
4. 用锚点字符串自动定位巨型注册函数区间，重提全部 Lua↔C 绑定到 `runtime/rebase_out/lua_bindings.*`，并与基线 diff 出 `removed_names`（**新版里消失的 Lua C 名字——最危险的破坏性变更**）和 `added_names`；
5. 重列 `lua51.dll` 关键 C API 导出 RVA、读取槽位知识库摘要。

### 报告 `runtime/version_rebase_report.json` 怎么读？
先看顶层 `verdict` 字段：

| `verdict` 值 | 含义 | 你该怎么做 |
|---|---|---|
| `no_module_change` | 7 个核心模块哈希全部没变（可能只是虚惊或补丁只换了资源） | 通常无需改 RVA；直接做 §8 只读冒烟确认桥仍在即可，**不要 `--update-manifest`** |
| `auto_rebase_ready_review_and_smoke_test` | 模块有变，但密码解密验证通过、无绑定名字消失、11 个锚点全部唯一命中 | 核对 `removed_names=0` 与 `zipcrypto.verified=true` 后：运行 `python tools/version_rebase.py rebase --apply --update-manifest` 写回主表与基线；按报告新 RVA 更新文档地址表；然后做 §5–§8 |
| `manual_attention_required` | 存在消失绑定名、密码验证失败或锚点非唯一/漂移 | **绝不加 `--update-manifest`（会把错误基线写死）**。按 §4–§7 逐项手工重算核实后，再刷新 manifest |

其他常用参数：
- `--game-dir "D:/.../miniworldLauncher"`：手动指定游戏目录；
- `--sample-uasset "<官方某个.uasset路径>"`：手动指定用于密码解密验证的官方样本；
- `--data-dir "<.../miniworddata112/data>"`：指定游戏 data 目录（默认读配置或 `%APPDATA%/miniworddata112/data`）；
- `--apply`：把 `runtime/rebase_out/lua_bindings.*` 写回正式 `runtime/lua_bindings.*`（不刷新 manifest 哈希基线）；
- `--update-manifest`：把当前模块哈希、当前锚点签名、当前密码与当前绑定名列表重写成新基线（**只在全部核实无误后执行一次**）。

---

## 4. 当函数锚点 `signature_drifted` / `ambiguous_candidates` 时的手工重定位路线

掩码签名只取函数开头约 72 字节，若编译器改了函数前导代码就会漂移。**不要猜地址**，改用函数内部的**独有字符串/导入表交叉引用**（`tools/pe_xref.py` 提供纯 stdlib 的 `PE` 类：`find_strings`、`lea_refs_to`、`call_refs_to`、`find_fn`（用 `.pdata` 精确函数边界）、`r2o`）。

### 已验证可用的手工锚点（2027-01-01 实测唯一命中）
- **`GetModelZipFileResType` impl**：搜字符串 `body.omod` 的 `lea` 引用，唯一落在该函数体内（当前版本 `0x1a5c5ad` 在 `[0x1a5c4d0,0x1a5c7f4)` 内）。
- **巨型 Lua 绑定注册函数**：`setBlockEx` / `setBlockAll`（`extract_lua_bindings.locate_registration_range` 已自动化，无需手跑）。

可直接复制运行的离线重定位片段（用**系统 `python`**，从仓库根执行）：

```python
import sys
from pathlib import Path
sys.path.insert(0, "tools")
from pe_xref import PE

dll = Path(r"<游戏目录>\libSandboxGame.dll")  # 或读环境变量 MW_GAME_INSTALL_DIR
pe = PE(str(dll))
for needle in [b"body.omod"]:
    strs = [(r, s) for r, s in pe.find_strings(needle) if s == needle]
    refs = pe.lea_refs_to([r for r, _ in strs])
    for lea_rva, str_rva, (fstart, fend) in refs:
        print(f"锚点 {needle!r} LEA@{hex(lea_rva)} -> 所在函数 [{hex(fstart)}, {hex(fend)})")
```
> 提示：`.text` 约 55 MB，纯 Python 正则全扫 `lea_refs_to` 一次大约十几到几十秒，属正常现象；尽量一次传精确字符串 RVA 列表，不要在大循环里反复扫全 `.text`。

### 按图索骥找其他函数的一般套路（先查总表防重复！）
1. 打开 `docs/function_links_registry.md` 找到目标函数旧行，看它引用的**常量字符串**（如错误文案、`body.omod`、`.obj`、格式串）或调用的**外部 DLL 导入名**（`libMiniBaseEngine!...` / `lua51!lua_...`）；
2. 有导入名先用 `PeRaw(game_dir/dll).imports()` 找 IAT 槽 RVA，再搜 `.text` 里 `call qword ptr [rip+disp]` 指向该 IAT 槽的位置，最后用 `pe.find_fn(rva)` 取 `.pdata` 函数起止（比裸 `find_fn` 盲目线性扫描准得多）；
3. 新 RVA 找到后**立即**用 capstone 反汇编前 30 条指令，确认参数读取寄存器（`rcx/rdx/r8/r9` 或 Lua 栈 1..N）与旧版签名一致，再写回 `docs/function_links_registry.md`（更新原行并追加新证据路径，禁止删旧证据）。

---

## 5. 虚表槽位重核（槽号也会变，别拿旧 slot 号硬调）

权威槽库在 `minworld_mcp/resources/slot_semantics.json`，当前重点槽：
- `World` **slot 85**：`bool(World*, WCoord*{int32 x,y,z}, int blockid, int state, int src=3)` 批量写块原语（封装走 `mw_native_block_write` / `POST /block_write`）；
- `World` slot 128：`int(World*, int blockid)` 状态值查询；
- `MainWorldProxy` slot 25：只读 getter。

重核流程（离线 + 在线结合）：
1. **离线重定位 `World` 虚表并展开槽 80–132 反汇编**（确认槽号是否移位）：
   ```bash
   # 系统 python；第一个参数是 libSandboxGame.dll 路径，第二个是类名或 vtable RVA
   python tools/vtable_disasm.py "<游戏目录>/libSandboxGame.dll" World --slots 80-132 --json
   ```
   用 `slot 85` 的特征签名（解引用 `WCoord*` 三个 int32、`src` 参数默认值、调用内层纯写原语）确认新槽号；同时用 `python tools/sdk_verify.py --dll "<游戏目录>/libSandboxGame.dll" --sdk-dir "<DumpSDK目录>" --json runtime/sdk_verify_report.json` 做 RTTI 类身份与槽数布局无关比对（若本机有 DumpSDK）。
2. **核对准入护栏知识库**：更新 `minworld_mcp/resources/slot_semantics.json` 的 `slot`、`disasm` 特征与 `updated` 字段，并同步修改 `minworld_mcp/native/mw_bridge.cpp` 内的 `kVettedSlots` 白名单 / `kForbiddenRvas` 黑名单后重编桥（见 §6）。
3. **游戏开图且桥在线后跑在线体检**（用 `.venv` Python）：
   ```bash
   ./.venv/Scripts/python.exe -c "from minworld_mcp import slot_policy; import json; print(json.dumps(slot_policy.check(), ensure_ascii=False, indent=2))"
   ```
   只有 `ok: true` 才允许继续调用 `mw_native_block_write`。**严禁**开启 `callv_unvetted` 去试没验证过的槽。

---

## 6. 原生桥 `mw_bridge.dll` 重核与重编

什么时候必须重编/重核桥：
- 报告里 `rebuild_mw_bridge_recommended == true`（`lua51.dll` / `luajit.dll` / `libSandboxGame.dll` 任一 SHA256 变化）；
- 桥注入成功但 `lua_state=false` 长时间不捕获（说明 IAT hook 目标偏移失效），或 `/lua` 指令计数 hook 超时失效。

步骤：
1. 在 `minworld_mcp/native/mw_bridge.cpp` 中定位针对 `lua51.dll` / `lua_State` 的硬编码偏移（搜索 `lua51.dll` 字符串及导出符号引用）：能用**导出符号名**（如 `lua_pcall`）解析的就不要写死文件偏移；若 hook 的是 `lua51.dll` 内部非导出函数（如内部 `luaD_call`/`luaV_execute` 包装），用旧版该函数的特征字节在新版 `lua51.dll` 里重定位并更新偏移。
2. 若更新了槽位白名单（§5），同步改 `mw_bridge.cpp` 的 `kVettedSlots` 和版本号字符串。
3. 仓库根目录重编（MSYS2 UCRT64 clang++）：
   ```bash
   clang++ -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static \
     -o minworld_mcp/native/mw_bridge.dll minworld_mcp/native/mw_bridge.cpp -lws2_32 -lpsapi
   ```
4. 重启/重注入游戏使新 DLL 生效：运行 `./.venv/Scripts/python.exe -m minworld_mcp.session_bootstrap <worldid>`（一键拉起、登录、进编辑态并确保桥注入；默认地图 `31024076992189`）。

---

## 7. 自定义 LuaJIT FR2 字节码 / opcode 重算（仅当 Lua `.luac` 反汇编全乱时做）

当前密码本在 `runtime/lua_opmap_full.json`（已验证 `CALL`=66 等，见 `docs/high_value_knowledge.md` §2.3）。仅当新版 dump 出的 `.luac` 用 `tools/lj_dis_clean.py` 解出来指令语义完全对不上时才重做：
1. **离线重 dump Lua 脚本**：用当前桥（若桥 Lua 仍正常）或离线包解出游戏最新 `.luac`（注意头部 `J\x90`、flags `0x08` 是否仍是 FR2）。
2. **提取当前 `lua51.dll` 副本供外部离线加载**：把游戏目录 `lua51.dll` 复制到测试目录（如 `route_c_test/lua51_copy.dll`），**在外部系统 Python 进程**用 `ctypes` 调它的 `luaL_loadbuffer`/`loadstring` 编译几段已知结构的 Lua 5.1 函数（如简单加法、冒号方法调用 3 个参数并 `return` 多值、`if` 分支、`t[k]` 表索引），然后用 `jit.util.funcbc`（或 `string.dump` 字节流）对照 opcode 号。参考 `runtime/lua_opmap_full.json` 的旧映射快速找出平移/置换规律。
3. 校准结果更新到 `runtime/lua_opmap_full.json` 并用 `tools/lj_dis_clean.py` 复解 `EncryptFile`/`ZipAssets` 对应 `.luac` 交叉核对参数个数。
- **绝对红线**：严禁在游戏进程内通过 LuaJIT FFI 调 `luaL_newstate` 或 `luaL_openlibs`（历史崩溃/ACE 风险红线）；严禁用游戏内 `jit.util` 做大规模盲 dump 导致卡死。

---

## 8. 上线前的「只读冒烟测试清单」（必须全绿才允许写操作）

把游戏开到一个测试地图编辑态（`./.venv/Scripts/python.exe -m minworld_mcp.session_bootstrap`），在仓库根目录用 `./.venv/Scripts/python.exe` 依次跑（**全是不破坏环境的只读/自恢复检查**）：

1. **桥与线程健康**：
   ```python
   from minworld_mcp import native_bridge as nb
   s = nb.status()["bridge"]
   assert s["lua_state"] is True and s["lua_tid"] == s["hwnd_tid"], s   # 线程一致才安全
   ```
2. **Lua 同步回读与超时护栏**：
   ```python
   r = nb.lua("return 1+1", timeout_ms=3000)
   assert r.get("ok") and r.get("results") == [2], r
   ```
3. **ZipCrypto 密码离线验证（不开游戏也能先跑）**：`route_c_local.inspect_encrypted_uasset(Path(官方样本uasset))` 的 `ok=True`（密码若改过，改用 `version_rebase` 报告里验证通过的新密码）。
4. **包类型识别接口在线复核**：对官方 `body.obj` 包的**完整 OS 路径**调 `UgcAssetMgr:GetModelZipFileResType(os_full_path, true)` 返回 `2`（不是 `-1`；`-1` 先查是不是传了相对路径）。
5. **Model 组件基线读取**：宿主玩家读 `cmp:GetModel()/GetSubmeshNum()`（`debug.getupvalue(mc.SetModel, 1)` 的 upvalue 名字在新版可能改名或换序号——若 upvalue 1 拿不到，遍历 `debug.getupvalue(mc.SetModel, i)` 找 `type(v)=="table" and type(v.GetSubmeshNum)=="function"` 的那个，别写死序号 1）。
6. **槽位准入护栏**：`slot_policy.check()` 返回 `ok=True`（`World` 虚表槽数 ≥130 且桥白名单一致）。
7. **最后才做一次最小写入正/负对照**：
   - 正对照：用 `mw_model_import`（或 `route_c_local.import_obj_local(..., restore_after=True)`）导入一个已知简单 `.obj` 立方体，验证 `submesh=1, matcount=1` 且 `restore_after=True` 自动逆序恢复宿主；
   - 清理：`route_c_local.remove_local_resource(lid, confirm=True)` 清理测试 lid（`RemoveResourceInfo` 只删 `serverId==""` 本地资源）。

---

## 9. 重算完成后的收尾登记（不写文档 = 下次又重算一遍）

全部冒烟通过后，当轮做完这 4 件事再结束：
1. **`docs/function_links_registry.md`**：把本次重算改变的所有 RVA/slot 更新进对应行（保留原参数语义与验证历史，新增「2027-XX-XX 版本重算」证据路径与报告 `runtime/version_rebase_report.json` 中的关键映射）。
2. **`docs/high_value_knowledge.md`**：同步更新 §1.3 / §3 地址表与密码值（如果密码真变了，必须写清验证样本）。注意删掉旧 `runtime/exact_bindings.json` 的过时假设：它是运行时观测产物，版本更新后如运行时发现键/绑定不一致需重新导出校准。
3. **`runtime/route_c_progress.json` / `docs/route_c_progress.md`**：用 `minworld_mcp.progress_ledger.record_progress(...)`（或 `PYTHONPATH=.` 调 Python 脚本写入）更新 `subject_identities` 的 DLL SHA256、`key_mappings` 里所有记了 RVA 的映射项，并把本次重算遇到的坑追加到进展流水。**写含 Markdown 反引号的文本时一律落盘 `.py` 脚本执行，绝不放进 bash 双引号 `python -c "..."`（bash 会吞反引号内容）**。
4. `pytest tests/ -q`（`.venv` Python）全绿后 `git commit` 并推送（若推送报 schannel 吊销检查失败，用 `git -c http.sslBackend=openssl -c http.sslCAInfo="$USERPROFILE/.workbuddy/system-ca-bundle.pem" push` 一次性参数）。

## 10. 应急 UI 备选通道的版本更新重校准

FGUI 应急备选（`minworld_mcp/ui_fallback.py`，工具 `mw_ui_tree_probe` / `mw_ui_fallback`）在版本更新后可能因界面改版而语义选择器失配，重校准路线：
1. 只读探测：`mw_ui_tree_probe(text="导入本地资源")` 等关键按钮文字，确认控件仍在 FGUI 树上（新版可能改文案/类名/路径）。
2. 失配处理：更新 `minworld_mcp/resources/resource_import.default.json`（v4 档案 `before_file_dialog` / `after_file_dialog` 步骤）的 `text/fgui_name/fgui_cls/fgui_path`；路径可用 `mw_ui_tree_probe` 实时返回的 `path` 刷新。
3. 门控不变：无论怎么改步骤，`mw_ui_fallback` 仍强制 `confirm=True` + 非空 `reason`；`MW_UI_FALLBACK=0` 仍可整体停用。备选通道永远不进主链，版本重算主路线仍是第 3 节的 `version_rebase.py`。
