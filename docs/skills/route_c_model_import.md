---
name: route_c_model_import
tier: T1
trigger: 需要把 .obj/.glb 模型导入当前世界（建图主链）
tools: [mw_brief, mw_model_import, mw_block_get, mw_asset_registry]
---

# 前置证据（证据先行）

1. `mw_brief` → `bridge.online == true`（lua_state=true，tid 绑定一致）；否则先走
   `session_login_recover` 配方，**禁止直接调导入工具**。
2. `mw_brief` → `assets.count`：同源文件（内容哈希命中）会自动缓存直挂，先看是否已有条目。

# 步骤

```python
# 1) 导入（路线 C 纯 API：本地打包加密 → AddNewResource(needUpload=false) → 几何验证挂载）
mw_model_import(input_path="D:/models/house.obj", target_height=6.0)
#    - 同一源文件再次导入自动命中资产登记表并几何验证挂载
#    - 已知 model_str 时可只传 model_str / asset_id 直接挂载验证

# 2) 查登记表
mw_asset_registry()                      # 全量条目
mw_asset_registry(input_path="...")      # 按源文件查缓存命中
```

# 验证判据（防兜底，不接受"看起来成功"）

- 返回体 `finished=true` 且几何判据通过（submesh/matcount 与源文件一致，非兜底网格）。
- 可用 `mw_block_get` 或几何回读确认挂载点在世界中真实存在。

# 回滚

- 挂错位置/想移除：`mw_model_local_remove(logic_id=..., confirm=True)`；
- 恢复宿主：`mw_model_recover(target="host_player", confirm=True)`。

# next

- 多模型+地形一次提交 → `scene_commit` 配方。
