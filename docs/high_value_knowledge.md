# 高价值未公开资产总册（官方未公布内容 · 强化索引）

> **定位**：这是本项目最核心、最难重新获得的逆向成果总索引（ZipCrypto 密码、Lua↔C 函数关联、虚表槽位、未公开内部 API、自定义 LuaJIT 指令编码）。
> 官方文档**没有**这些资料；一旦上下文压缩或换了新 agent，**先读本册**。
> - 验证标记：`✅ 实测`（真机运行验证）/ `🔍 反汇编`（离线静态确认）/ `⚠️ 推断`（未闭环，严禁盲用）。
> - 地址纪律：文中 RVA 均相对各自模块基址（**禁止**把 ASLR 后的 VA 当固定地址）。版本更新后**先跑** `python tools/version_rebase.py`（系统 Python），按 `docs/version_rebase_playbook.md` 重算地址，不要手改本册前先验证。
> - 字段级精确参数与全量函数联系以 `docs/function_links_registry.md` 为准（本册是它的「高价值置顶索引 + 抗版本锚点」），不重复维护两套参数细节。

---

## 1. 压缩包加密与包格式（路线 C 根基）

### 1.1 ZipCrypto 密码与加解密链
| 项 | 高价值内容 | 验证 | 抗版本更新锚点 / 重算方式 |
|---|---|---|---|
| **ZipCrypto 密码** | **`M1N1w;,UGC_aSS5t`**（16 字节 ASCII） | ✅ 实测：Python `zipfile.ZipFile(...).read(name, pwd=b"M1N1w;,UGC_aSS5t")` 直接解开 22 个官方 `.uasset` 与 `resourceList.data` | **无需登录游戏即可找回**：`python tools/version_rebase.py` 用字节模式（连续 `mov dl, imm8` + 后缀 `lea rdx` 追加 `"t"`）重提取，并自动拿官方样本 `.uasset` **真解密验证** |
| 密码构造函数 | `libSandboxGame.dll` `sub_0x2e4cf70`（`.pdata [0x2e4cf70, 0x2e4d255)`） | 🔍 | 指令特征：前 15 字符逐条 `mov dl, imm8` + `lea rcx,[rsp+0x40]` + `call 0x1d93c10` 压入流，随后 `lea rdx, ["t"]` 拼接第 16 字符。掩码签名已存 `runtime/version_manifest.json` |
| 解压 / 加密压缩实现 | 解压到 `temp/`：`sub_0x2e4d260`；加密压缩：`sub_0x2e4dc60` | 🔍 + ✅ | 由 `UgcAssetMgr:ZipAssets`（绑定 `0x1764590` → impl `0x1a81c70`）内部调用，顺序：解压暂存 zip → 写 `desc.json` → ZipCrypto 加密 |
| 加密包标志 | zip entry `flag_bits = 0x0003`（ZipCrypto 加密 + 数据描述符），deflate `method=8`；Python 标准库 `zipfile` 可直接解密读，但**不能**用 Python `zipfile` 直接写出 ZipCrypto——**必须**走游戏内 `mrm:EncryptFile` 产出加密包 | ✅ | 离线校验已集成在 `route_c_local.inspect_encrypted_uasset()` |

### 1.2 `assetType=2`（OBJ 场景模型）官方 `.uasset` 真实格式（纠正历史误判）
- **官方实物证据**：离线解开本机 22 个官方 Mod OBJ 包（路径模板 `data/w*/ugc/mods/*/assets/obj/*.uasset`），根目录布局为：
  - **原始 Wavefront `.obj`**：常见 `body.obj` 或多组 `body0.obj` / `candyzombie_mine.obj`（内部 `g body0`/`g body1` 对应多材质）。**我们实测单材质统一规范化成 `o body` + 首面前 `usemtl body` 放 `body.obj`**。
  - **贴图**：`body.png`（多材质对应 `body0.png`/`body1.png`/`bodyN_emi.png` 自发光）。文件名与 OBJ 材质/组名 `body` 对应是绑定贴图的关键。
  - **`desc.json`**：根目录 JSON（`{author, cTime, cver, id, name, owner, type:2}` 等，由 `mrm:EncryptFile` 自动注入生成）。
  - **不含 `.mesh`、不含 `.importer`**（可有 `mtllib` 引用但 zip 内无 `.mtl`）。`ModelImportExe modelType=0` 产出的 `.mesh`/`.importer` 是**中间格式，塞进 OBJ 包会导致 `submesh=0, matcount=0`**。
- **安全红线**：`route_c_test/sample_packets/` 下历史自产的 `.assetpacket` **严禁加载进游戏**（曾触发 `0xC0000005` 访问违例崩溃）。

### 1.3 模型类型与解析底层函数（`libSandboxGame.dll`）
| Lua 调用 | 绑定 RVA | impl RVA | 精确参数与返回语义 | 状态与坑 |
|---|---|---|---|---|
| `UgcAssetMgr:GetModelZipFileResType(path, iszip)` | `0x1758d00` | `0x1a5c4d0`（存档 `runtime/getmodelziptype_1a5c4d0.asm`） | 冒号调用（栈1 self、栈2 path、栈3 bool）。根目录有 `body.omod` → `1`（OMOD）；遍历条目剥掉目录前缀后有以 `.obj` 结尾者 → `2`（OBJ）；否则 `-1` | ✅ **必须传完整 OS 绝对路径（正斜杠）**；传 `data/w...` 相对路径恒返回 `-1`（卡在打开 zip 阶段）。`iszip` true/false 对存在完整路径结果相同 |
| `UgcAssetMgr:ParseModelStr(s)` | `0x175a5f0` | `0x1a6b9f0` | 按首个 `_` 切前缀：`UGCObj`→`type=6`，`UGCOmod`→`7`，`UGCPackage`/`UGCEngPrb`→`8`，`UGCGameObject`→`11` | ✅ 决定 `UGCObj_<lid>` 走 OBJ 场景模型解析分支 |
| `UgcAssetMgr:ZipAssets(json, fileName, dir, iszip, extra)` | `0x1764590` | `0x1a81c70` | 共 6 栈位；要求暂存 zip 在 `<dir>temp/<fileName>`（先强制存在性检查），`iszip=true` 解压暂存并写 `desc.json` 后 ZipCrypto 加密为 `<dir><fileName>` | ✅ 经 `mrm:EncryptFile` 封装调用即可，**必须串行**（共用 `temp/`） |

---

## 2. Lua ↔ C 函数关联与绑定全表（官方未公布的核心映射）

### 2.1 全表资产与提取原理
| 资产 / 工具 | 路径 | 内容与用法 |
|---|---|---|
| **Lua↔C 绑定全表** | `runtime/lua_bindings.csv` / `.json` / `.md`（git 追踪） | 共 **2007 对**（1732 个去重 Lua 名）：C 函数注册 1241、成员变量访问器 703、常量指针 63。字段：`lua_name, kind(func/var/const), c_func_rva, call_import, tags, note, at_rva, c_func_is_thunk` |
| 运行时精确绑定表 | `runtime/exact_bindings.json`（git 追踪） | 运行时（`runtime_observed` 权威）校准的 Lua 名 → 精确 C 绑定（含 `.add`/`.call` 等元方法与动作类） |
| **自动提取器** | `tools/extract_lua_bindings.py` | `python tools/extract_lua_bindings.py <game_dir> --auto-range`（用系统 Python，需 capstone）。`version_rebase.py` 内部也直接调用它的 `extract()` |
| 提取原理 | 巨型注册函数 `.pdata` 范围 `0x16c63a0–0x16d6e53`（68 KB） | 模式：`lea rdx, [rip+Lua名字串]` + `lea r8, [rip+C函数]` + `call [rip+IAT注册函数]`。**版本抗漂移锚点**：用字符串 `"setBlockEx"`（兜底 `"setBlockAll"`）的 `lea` 交叉引用反查 `.pdata` 区间即可唯一找到该函数，无需写死 RVA |
| kind 判定的混淆导入名 | `libtolua.dll` 导入：`tkggWEeInXHz9h`→func、`ycWqTJNV9KuEE1`→var、`e9KlCyd6RlIK`→const | **不抗版本点**：混淆导入名可能随版本变化；提取器已加兜底（名字不在映射表时按 `c_func_rva` 是否落在可执行节自动推断 func/const 并标 `kind_inferred`） |

### 2.2 高价值方块/场景 C 绑定（写块防崩溃教训！）
| Lua 名 | C 函数 RVA（当前版本） | 关系与血泪教训 |
|---|---|---|
| `setBlockEx` | 见 `lua_bindings.csv`（`NOTE_OVERRIDES` 标注） | 写入口主链 → 内部经 World 槽 128（state）/ **槽 85**（纯写入原语）。**曾因直接裸调未确认签名写入口导致游戏崩溃（崩溃 #2）** |
| `setBlockAll` / `setBlockAir` / `replaceBlock` | 同上 | 批量写 / 置空气 / 替换块入口 |
| `destroyBlock` / `destroyBlockEx` | 同上 | 破坏方块入口 |
| `getBlockID` / `getBlockData` | 同上 | 读入口；`getBlockID` 与写入 blockid 同空间（如 605 实测读回 605） |

### 2.3 自定义 LuaJIT 2.1（FR2 双槽帧）字节码指令编码（极难重算，务必保护）
- 游戏 Lua 字节码头为 `J\x90`，flags `0x08`（`BCDUMP_F_FR2`，双槽帧 FR2）——**不是标准 LuaJIT 公开字节码布局**。
- 校准后的 opcode 映射表：**`runtime/lua_opmap_full.json`**（git 追踪，已含全部 opcode 号 → 名称）。
- 核心指令编码（✅ 用外部 `lua51_copy.dll` 离线校准 + raw word 核验）：
  - 字编码：`op = w & 0xff`，`A = (w>>8)&0xff`，`C = (w>>16)&0xff`，`B = (w>>24)&0xff`，`D = C + B*256`。
  - `CALL` **op=66**：函数在 `R[A]`，`R[A+1]` 保留槽，**实参在 `R[A+2]..R[A+C]`**（冒号调用 `R[A+2]`=self），**返回 `B-1` 个存 `R[A]..R[A+B-2]`**（此前旧密码本把 66 错标为 UCLO，已纠正）。
  - 相邻码：`CALLT`=68、`CALLM`=67、`UCLO`=63、`FNEW`=64、`JMP`=88（跳 `pc + (D-32768)`）、`ISF`=14、`IST`=15、`ISEQP`=11。
  - `TGETS`/`TSETS` 字段名在常量 `K[C]`；`jit.util.funcbc` 在高位 `B>=128` 时返回 `cdata`，必须 `tonumber` 否则漏指令。
- 干净反汇编器：`tools/lj_dis_clean.py`（`disasm_file(path, name_filter=None)` 返回带寄存器/槽位语义标注的文本；CLI：`python tools/lj_dis_clean.py <file.luac> [--filter 名]`）。
- 重算锚点：若版本更新改了 opcode 编号，用**外部 Python + 独立 `lua51.dll` 副本** `loadstring` 已知 Lua 源码片段后比对指令序列校准。**红线：严禁在游戏进程内 FFI 调用 `luaL_newstate` / `luaL_openlibs`**（会崩游戏或触发 ACE）。

---

## 3. 虚表槽位（vtable slots）与原生桥护栏（不抗硬编码盲调，故配知识库+护栏）

| 项目 | 精确内容 | 验证与位置 |
|---|---|---|
| **槽位知识库（单一权威）** | `minworld_mcp/resources/slot_semantics.json`（git 追踪、随 wheel 分发） | 含 `vetted_slots`（类、槽号、C++ 签名、参数编码、安全等级、实测记录）、`forbidden_rvas`、`probe_whitelist` |
| **`World` 槽 85（纯写入原语）** | 签名 `bool(World*, WCoord*{int32 x,y,z}, int blockid, int state, int src=3)`；封装参数 `arg1="x,y,z"` 坐标串、`arg2=blockid`、`arg3=state`（槽 128 结果通常为 0）、`arg4=src`（默认 3） | ✅ `verified_live`：写 `(10,60,8)` blockid 605 后 `GetBlockID` 读回 605，幂等；C++ 批量端点 `POST /block_write`（实测约 3.9µs/格）。对外只暴露 **`mw_native_block_write`** |
| `World` 槽 128 / `MainWorldProxy` 槽 25 | 槽 128：`int(World*, int blockid)`（返回 state 参数基准）；`MainWorldProxy` 槽 25：`void*(MainWorldProxy*)`（只读 getter） | ✅ `verified_live`，记录于同一 JSON |
| 准入护栏 | 桥内 `kVettedSlots` 白名单 + `kForbiddenRvas` 黑名单 + `callv_unvetted` 开关（默认关闭未验证槽直调） | 镜像 Python 校验：`minworld_mcp/slot_policy.py` 的 `check()`（核对桥版本白名单 + RTTI World 槽数 ≥130）。**版本更新后必须先重核再开放写槽** |

### 原生桥（`mw_bridge.dll`，版本 v2.7.7，端口 `127.0.0.1:7801`）
- 形态与源码：`minworld_mcp/native/mw_bridge.cpp`（clang++ 构建命令见 §7）；产物 `minworld_mcp/native/mw_bridge.dll`（随包分发）。
- 注入与 `lua_State` 捕获：普通权限 `OpenProcess` 会被 ACE/UIPI 拒绝，需**提权助手**（`native_helper.py`，一次 UAC 后常驻并自动重注入）。`lua_State*` 由桥的 IAT hook 在游戏每帧调 Lua 时**自动捕获**，不依赖任何外部脚本注入；`mw_bridge` 内部 IAT hook 偏移依赖 `lua51.dll` 版本（若 `lua51.dll` 哈希变了，必须重核偏移并重编桥）。
- 调用安全三铁律：① `lua_tid == hwnd_tid` 才下发 UI/Lua 敏感指令（否则死窗口假死）；② Lua 指令由桥内**指令计数 hook**强制超时，不会卡死游戏主线程；③ Token 鉴权（直接 urllib 请求 7801 会 401，必须走 `minworld_mcp.native_bridge` Python 客户端）。

---

## 4. 未公开游戏内 Lua/C++ API（纯 API 替代 UI 的核心武器）

### 4.1 本地模型资源管理链（路线 C 全部用这套，已 100% 跑通）
| API | 精确签名 / 入口 | 返回与行为要点（踩坑后实证） |
|---|---|---|
| 获取资源管理器 `mrm` | `UGCMapResourceMgr` 单例（`mrm:GetCurMap()` 取当前编辑地图 `curMap`） | 不在 UGC 地图编辑态时 `curMap` 为 nil，先确保进图 |
| `mrm:EncryptFile` | `mrm:EncryptFile(resId, dir, fileName, iszip, assetType, name, desc, width, height, alpha)`（`UGCMapResourceMgr.lua:637–659`） | 10 个显式参数；内部拼 `desc` JSON 并调 `ZipAssets(json, fileName, dir, iszip, "")`。前置：先把普通 zip 放到 `<dir>temp/<fileName>`。返回 `(true, outPath)`，自动清理 `temp/` |
| `UGCMapResourceImport` 实例 | `(UGCClassList.UGCMapResourceImport or ClassList.UGCMapResourceImport).instance()` | **坑**：`_G.UGCMapResourceImport` 是 **boolean 特性开关**（不是类）。`PrepareImportTask(2)` 返回 `{dir, zipDir, logicId:"s_<数字>_<数字>", fileName:"<lid>.uasset", filePath:".../temp/<fn>", assetType:2}`，且**会删建 `temp/`**，所以暂存 zip 必须在它返回之后再写入 |
| `curMap:AddNewResource` | `curMap:AddNewResource(lid, 2, {name, desc, fileSize=gFunc_getStdioFileSize(rel), fileName=lid, folderIndex=0, fileType=0或50, needUpload=false, serverId=""}, function() end)` | 本地零上传注册：`isLocal=true, serverId="", Status=91`；`fileType=0`（`BLOCK_MODEL`）与 `50`（`IMPORT_BLOCK_MODEL`）均实测挂载成功。随后 `curMap:Save()` 持久化 |
| `curMap:RemoveResourceInfo` | `curMap:RemoveResourceInfo({lid}, false)` + `curMap:Save()`（`UGCMapResource.lua:606–633`） | **首参必须是 id 数组 table**（不是单个字符串！），`R2` 控制保留标志。实测同时从内存资源表移除并自动删磁盘 `.uasset`；仅用于 `serverId==""` 的本地资源 |

### 4.2 模型挂载与真实几何判据（防「假成功」核心方法）
- **代理表陷阱**：`GO:FindObject(uin):GetComponent("Model")` 返回的是 Lua 闭包代理表 `mc`（`GameObject.lua:3200`），不暴露 `GetSubmeshNum`。取真实组件表：`local _, cmp = debug.getupvalue(mc.SetModel, 1)`（upvalue 1 名 `cmp`）；或原生 `actor:SureModelComponent()`（`smc`）。
- **挂载**：`cmp:SetCustomModel(true)`（`Model.lua:2473–2487` → `smc:SetIsEnable(bool)`）+ `cmp:SetModel("UGCObj_<lid>")`（`Model.lua:895–978`）。
- **真实指标**（都在 `cmp` 上调）：`cmp:IsLoadModelFinished()`、`cmp:GetSubmeshNum()`、`cmp:GetMaterialCount()`、`cmp:GetModel()`、`cmp:GetCustomModel()`。
- **四类基线对照**（负对照缺失会误判！）：
  1. 正常皮肤 `skin_259`：`submesh=3, matcount=3, finished=true, custom=false`；
  2. **不存在 lid 负对照**：瞬间 `submesh=0`，约 0.8s 回退**引擎默认兜底网格 `submesh=3, matcount=3, finished=true`**——此时 `GetModel()` 仍等于传入串！所以**绝不能只看 `submesh>0` 或 `GetModel()==str`**，必须多轮轮询稳定 + 防兜底护栏；
  3. 错格式包（`.mesh` 塞 OBJ 包）：`submesh=0, matcount=0`；
  4. 真 OBJ 成功：连续多轮稳定 **`submesh=1, matcount=1, finished=true`**（单材质立方体）。
- **宿主恢复必须逆序**（反序会卡在 `submesh=1`）：`cmp:SetCustomModel(true)` → `cmp:SetModel(原模型)` → 延时 ~1.2s → `cmp:SetCustomModel(原custom布尔)` → 复核 `submesh/matcount`。

### 4.3 官方 Lua 工具模块与 Lua 环境硬规则
- **官方能力走 7801 直调，不走 7800 HTTP**：`mw_official_tool(module="luascript.ugc.mcp.tools.*", tool_name=..., args=...)` 在游戏主状态经原生桥直接调官方 Lua 工具模块（如 `ResourceAssetTools`、`AssetCreationTools`），同步返回结构化结果。原来三套 7800 客户端（`official_bridge.py`、`official_mcp.py`、`mw_7800_*`）已于 2027-01-01 删除。
- **临时测试空壳对象**：`GO = package.loaded["luascript.ugc.framework.services.GameObjectService"]`，`go = GO:CreateEditEmptyActor()`（`GameObjectService.lua:313–323` 内部 `SetNeedSaveInChunk(false)` 不写地图存档）；用原始返回的 `go`（`go:GetComponent("Model")` 直接是真组件表，`go.actor` 存在）——注意 `GO:FindObject(go.id)` 返回的另一个包装器行为不同；清理用 `go:Destroy()`。空壳对象（`ObjType.Empty`）只做几何指标验证，**不保证画面渲染**。
- **Lua 环境硬规则**：全局 `JSON` 必须冒号调用 `JSON:encode(v)`（点调用报 method format 错）；**不能把 userdata（Vector3/Model）放进 table 编码**；Lua 5.1 **无 `table.pack`**（用 `{n=select('#',...), ...}`）；`load` 字符串里禁止裸表达式语句 `a and b()`（写 `if a then b() end`）；`_G.GameCamera` 几个坐标 getter 是 C 函数且返回值不往简单 Lua 栈吐坐标，**别盲调**。

---

## 5. 桥 DLL 重编命令（`lua51.dll` 偏移或槽白名单变化时用）
在仓库根目录执行（MSYS2 UCRT64 clang++，产物仅依赖系统 DLL）：
```bash
clang++ -target x86_64-w64-mingw32 -shared -O2 -g0 -fno-exceptions -fno-rtti -static \
  -o minworld_mcp/native/mw_bridge.dll minworld_mcp/native/mw_bridge.cpp -lws2_32 -lpsapi
```
重编后重新运行提权注入助手（`tools/start_native_bridge_admin.bat` 或 `native_bridge.ensure_injected`）并核对 `version` 与 `slot_policy.check()`。
