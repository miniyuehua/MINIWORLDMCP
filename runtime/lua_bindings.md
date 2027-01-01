# Lua↔C 注册对索引（自动生成，勿手改）

- 来源：libSandboxGame.dll `0x16c63a0-0x16d6e53`，共 **2007 对**（去重后 1732 个名字，重名多为多库同名注册）
- 全表：`runtime/lua_bindings.csv` / `.json`（列：lua_name, c_func_rva, call_import, tags, note）
- 提取工具：`tools/extract_lua_bindings.py <game_dir>`（可对新版本重跑）

## 注册调用分布（libtolua 混淆导入名）

- `libtolua.dll!tkggWEeInXHz9h`: 1241
- `libtolua.dll!ycWqTJNV9KuEE1`: 703
- `libtolua.dll!e9KlCyd6RlIK`: 63

## 分类统计

- other: 719
- read: 653
- write: 351
- world: 219
- block: 201
- render: 149
- data: 125
- entity: 115
- ui: 75
- item: 27
- event: 24

## 关键入口（有 note 标注）

| lua_name | c_func_rva | note |
|---|---|---|
| getBlockID | 0x16b47a0 | 读入口：与写入 blockid 同空间（605 实测） |
| setBlockAll | 0x16be4c0 | 写入口：内核=World 虚表槽 85 纯写入原语 |
| setBlockAir | 0x16be420 | 写入口：置空块 |
| destroyBlock | 0x16b1f40 | 写入口：破坏方块 |
| setBlockData | 0x16be9a0 | 写入口：写方块数据 |
| getBlockID | 0x16b4820 | 读入口：与写入 blockid 同空间（605 实测） |
| setBlockAll | 0x16be5a0 | 写入口：内核=World 虚表槽 85 纯写入原语 |
| setBlockAll | 0x16be780 | 写入口：内核=World 虚表槽 85 纯写入原语 |
| destroyBlock | 0x16b2030 | 写入口：破坏方块 |
| destroyBlockEx | 0x16b21d0 | 写入口：破坏方块（扩展参数） |
| setBlockData | 0x16bea40 | 写入口：写方块数据 |
| setBlockData | 0x16bec60 | 写入口：写方块数据 |
| replaceBlock | 0x16be070 | 写入口：替换方块 |
| setBlockEx | 0x16bede0 | 写入口主链：→0x1bf5560→World槽128/85（崩溃#2后禁直调本体） |
