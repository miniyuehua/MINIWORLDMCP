# MiniWorld MCP（迷你世界纯 API 自动化 MCP Server）

面向智能体自动建图、模型导入与场景控制的标准 **Model Context Protocol（MCP）** 服务端（支持 `stdio` 与 `streamable-http`），可直接接入 WorkBuddy、Claude Desktop、Cursor 等 MCP 客户端。

设计原则：主链全部走游戏 API（进程内 Lua 桥 + 原生端点），零 UI 点击、零文件对话框、零云上传审核；仅用于开发者/编辑模式下的个人创作自动化。

## 核心功能

| 能力 | 说明 |
|---|---|
| **本地模型导入** | `.obj` / `.glb` → 自动规范化打包 → 本地注册挂载（不经过云上传），带内容哈希缓存与几何校验；配套查询 / 删除 / 换装 / 恢复 |
| **方块与场景建造** | 单点读写、批量放置/删除（带准入护栏的高速批量通道）、声明式场景提交（方块 + 模型 + 传送一次性完成），回读校验保证数据完整 |
| **语义层建造** | 8 类封闭词表结构化任务（墙/平台/盒体/柱阵/阶梯/塔等）毫秒级生成建造计划，执行引擎支持成本预估（dry_run）、断点重放、自动验证反馈 |
| **会话与开图** | 游戏拉起、登录、进图全 API 化，冷启动一键完成；地图列表 / 打开地图 / 状态查询 / 传送 |
| **Lua 与官方模块** | 沙箱化 Lua 执行入口（持久会话 / 批处理 / 条件等待），可调用游戏内置官方工具模块 |
| **分层工具面** | 观测证据包 → 纯 API 主链 → 门控应急 UI 备选 → 深层诊断，按需裁剪暴露省 token；每步决策可依据证据快照与路由建议 |

工具总数与签名以自动生成的索引为准：`docs/capability_index.md`（机器可读版 `runtime/capability_index.json`）。

## 安装

```bash
cd <repo>
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 测试依赖（pytest / lupa 等）
.venv\Scripts\python.exe -m pip install -e .
```

## 接入 MCP 客户端

**stdio（推荐）**：
```json
{
  "mcpServers": {
    "miniworld": {
      "command": "minworld-mcp",
      "args": []
    }
  }
}
```
也可在 `command` 指定仓库 `.venv/Scripts/python.exe`、`args` 指定 `["<repo>/server.py"]`。在 WorkBuddy 保存后需到连接器管理页点 **信任（Trust）**。

**Streamable HTTP（可选）**：
```bash
python -m minworld_mcp --transport streamable-http --host 127.0.0.1 --port 8765
```
非回环绑定必须配置 `MW_MCP_HTTP_TOKEN`（自带 Bearer 鉴权与 Host 白名单）。

接入后智能体会通过服务器内置的分层引导与 `mw_brief` 证据快照获得完整使用说明，无需阅读本仓库文档。

## 安全说明

- 桥只绑定回环地址（127.0.0.1），使用随机 Token 鉴权、指令计数超时护栏与操作白名单；
- 提权注入需用户显式运行提权脚本并同意一次 UAC；不对外连接、不绕过反作弊；
- 非回环 HTTP 绑定强制鉴权，否则拒绝启动；
- 仅用于开发者/编辑模式，请遵守游戏用户协议与当地法律法规。

## 常用环境变量

| 变量 | 作用 |
|---|---|
| `MW_RUNTIME_DIR` | 运行时目录 + 显式隔离（设置后不读共享镜像、不误连真实游戏） |
| `MW_GAME_INSTALL_DIR` | 游戏安装目录覆盖 |
| `MW_GAME_DATA_DIR` | 游戏数据目录覆盖 |
| `MW_AUTO_INJECT=0` | 关闭自动注入 |
| `MW_UI_FALLBACK=0` | 停用应急 UI 备选通道 |
| `MW_DEEP_NATIVE=0` | 停用深层原生逃生舱 |
| `MW_MCP_HTTP_TOKEN` | HTTP 传输鉴权 Token |

## 测试

```bash
# 全量单测（.venv，自动隔离真实游戏桥）
./.venv/Scripts/python.exe -m pytest tests/ -q
# 若改过工具列表或工具签名，重新生成索引并校验一致
python tools/build_capability_index.py --check
```

## 文档目录

仓库 `docs/` 下按主题组织：能力索引与工具签名（`capability_index.md`）、桥协议与注入机制（`native_bridge.md`）、语义层与路由表（`skills/README.md`）、各专项实现说明与开发过程记录。内部实现细节与开发协作文档不构成使用承诺，接口以 MCP 工具签名与运行时索引为准。
