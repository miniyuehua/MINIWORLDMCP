---
name: scene_commit
tier: T1
trigger: 一次性提交方块地形 + 模型 + 传送（原子建图）
tools: [mw_brief, mw_scene_commit, mw_block_get, mw_job_status]
---

# 前置证据

1. `mw_brief` → `bridge.online == true`、`game.found == true`。
2. 方块预算：单次请求上限 20000 格（`MAX_BLOCKS_PER_REQUEST`），超限分批。

# 步骤

```python
mw_scene_commit(
    blocks=[{"x":0,"y":8,"z":0,"blockid":1,"state":0}, ...],
    models=[{"model_str": "...", "pos": [x,y,z]}],   # 可选
    teleport=[x, y, z],                              # 可选
)
```

# 验证判据

- 返回 `job_id`；用 `mw_job_status(job_id=...)` 轮询至 finished。
- 抽查关键坐标：`mw_block_get(x,y,z)` 的 blockid 与提交值一致。

# 回滚

- 错误区域：`mw_block_remove_blocks` 反向清除；
- 大面积错误：重新 `mw_scene_commit` 覆盖提交（幂等写）。

# next

- 单点修正用 `mw_native_block_write`（C++ 槽 85，约 3.9µs/格）。
