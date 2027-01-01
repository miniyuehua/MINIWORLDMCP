> **【历史归档 · 7800 官方 MCP 调研记录】** 7800 HTTP 包装客户端（`official_mcp.py`、`mw_official_mcp_call`、`mw_7800_*`）已于 2027-01-01 删除；如需官方能力，用 `mw_official_tool` 经 7801 原生桥调用游戏内 `luascript.ugc.mcp.tools.*` 模块。本文保留对官方工具参数形态的参考资料价值，但不再描述本项目的主调用链。

# 游戏内置官方 MCP（7800 端口）工具清单

> 来源：对 `http://127.0.0.1:7800/mcp` 发起 MCP `initialize` + `tools/list` 实测抓取（uprefab-mcp，协议版本 2024-11-05）；原始 2.8MB JSON 为本地抓取，留在 `runtime/official_tools.json`（`runtime/` 已被 `.gitignore` 忽略，可随时对 7800 重新抓取生成）。

## 接入方式

- **端点**：`http://127.0.0.1:7800/mcp`（仅 POST，JSON-RPC 2.0，服务名 `uprefab-mcp`）。
- **可用时机**：游戏进入地图（编辑器 / 试玩）后响应；停在大厅时端口只监听不响应。
- **无需**：Lua 桥在线、管理员权限、鼠标、MWRC 注入。脚本组件 `create_script_component` 支持 `code`+`uiid` 原地更新，可无头改写并重启脚本。
- **本仓库调用**：`mw_official_mcp_status()` 查状态；`mw_official_mcp_call(tool_name, arguments, confirm=...)` 代理任意工具（`delete_*`/`remove_*` 需 `confirm=true`）。
- **工具总数**：118。另有 MCP 协议自带 `initialize` / `tools/list` / `tools/call`。

## 工具分类总览

| 分类 | 数量 |
| --- | --- |
| 状态 / 会话 / 关闭 | 7 |
| 预制体 / 节点 / 组件（读取与验收） | 16 |
| 预制体 / 节点 / 组件（创建与修改） | 27 |
| 资源 / 配置 / 蓝图 / 批量验收 | 12 |
| UI 工程 | 12 |
| AI 行为树 | 21 |
| 技能 / 时间线 | 20 |
| 脚本 / 触发器 / 场景数据类型 | 3 |


## 状态 / 会话 / 关闭（7）

### `ping`
Health check. Returns server time and a fixed pong string.
- 必填：`[]`；全部参数：`[]`

### `mcp_status`
Report MCP server health, current login uin, opened prefab and loaded libs.
- 必填：`[]`；全部参数：`[]`

### `ai_status`
Return the current AI project session state without opening the editor.
- 必填：`[]`；全部参数：`['owid']`

### `init_session`
Ensure ScenePrefabMgr is logged on (LogOn) and the map default prefab lib is plugged. Must be called before any prefab tool that touches the lib.
- 必填：`['owid']`；全部参数：`['owid', 'uin']`

### `init_ai_session`
Initialize the headless AI project library session for a world.
- 必填：`['owid']`；全部参数：`['owid']`

### `close_prefab`
Save and close the current prefab (sets curPrefab to nil).
- 必填：`[]`；全部参数：`[]`

### `close_ui_project`
关闭 MCP 常驻的 UI 工程编辑会话并保存。重要：用 keep_open 创建/编辑 UI 后，若接下来要在 UI 编辑器里手动编辑该工程，必须先调用本工具释放常驻 model，否则编辑器再打开会与常驻 model 冲突（DevUINode 野指针）导致崩溃。
- 必填：`[]`；全部参数：`['uiid']`


## 预制体 / 节点 / 组件（读取与验收）（16）

### `list_prefabs`
List all prefabs currently loaded in the map's default lib for the given owid.
- 必填：`[]`；全部参数：`['libdir', 'owid']`

### `list_nodes`
List all nodes in the prefab (flat, with parent_uuid for hierarchy).
- 必填：`['prefab_uuid']`；全部参数：`['owid', 'libdir', 'prefab_uuid']`

### `get_node`
Return a single node's meta + serialized form (NormalSerialize).
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['node_uuid', 'owid', 'libdir', 'prefab_uuid']`

### `get_prefab_tree`
Return the full serialized prefab tree (Prefab -> Node -> Component -> SceneData) as JSON, using NormalSerialize format (what gets written to .uprefab).
- 必填：`['uuid']`；全部参数：`['uuid', 'owid', 'libdir']`

### `get_prefab_dependencies`
List external UGC resource ids this prefab depends on (Model / Material / Item / PrefabRefer / ...). Built-in numeric ids are NOT included.
- 必填：`['uuid']`；全部参数：`['uuid', 'owid', 'libdir']`

### `find_prefab_refers`
Walk the prefab and list every PrefabRefer in it, marking which targets are missing from the lib.
- 必填：`['prefab_uuid']`；全部参数：`['owid', 'libdir', 'prefab_uuid']`

### `get_prefab_refer`
Read the PrefabRefer info on a node (if any).
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['node_uuid', 'owid', 'libdir', 'prefab_uuid']`

### `list_node_components`
List all components on a node, with current property values.
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['node_uuid', 'owid', 'libdir', 'prefab_uuid']`

### `get_component_schema_for_node`
Return the merged schema of a component as installed on a specific node: property names + SceneData types + current values + defaults from registry.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name']`；全部参数：`['owid', 'prefab_uuid', 'component_name', 'node_uuid', 'libdir']`

### `list_component_types`
List all components available in current runtime, each with its property definitions.
- 必填：`[]`；全部参数：`['name_filter']`

### `get_prefab_preset`
Return one preset definition, including create step, component defaults, arrays and acceptance hints.
- 必填：`['preset_id']`；全部参数：`['preset_id', 'include_defaults', 'include_acceptance']`

### `list_prefab_presets`
List high-level MCP prefab presets that can create configured prefabs from a preset_id.
- 必填：`[]`；全部参数：`['include_unverified', 'include_steps', 'category']`

### `list_prefab_capabilities`
List supported MCP prefab/resource generation capabilities, including template ids, semantic kinds, config assets, and optional official prefab names.
- 必填：`[]`；全部参数：`['include_official_variants', 'category']`

### `screenshot_prefab`
Take a thumbnail snapshot of a prefab and write it to the resource library's standard thumbnail path. The prefab must already be instantiated in the editor (root.instanceid present). If not, open it in the editor firs…
- 必填：`['prefab_uuid']`；全部参数：`['owid', 'libdir', 'prefab_uuid']`

### `validate_prefab`
Statically validate a prefab: duplicate uuids, unknown components, dangling refers, cyclic refers, illegal SceneData types. Returns structured errors/warnings (does not modify).
- 必填：`['prefab_uuid']`；全部参数：`['owid', 'libdir', 'prefab_uuid']`

### `accept_prefab`
Run read-only acceptance checks for one prefab: validate, save visibility, dependencies, refers and components.
- 必填：`[]`；全部参数：`['owid', 'include_components', 'name', 'uuid', 'preset_id', 'libdir', 'expected']`


## 预制体 / 节点 / 组件（创建与修改）（27）

### `create_prefab`
Create a new empty prefab and add it to the map's default lib. UUID is generated by SceneTreeUUIDMgr. classType accepts a string name ('Entity' / 'Block' / 'Mob' / 'Item' / 'Pos' / 'Area' / 'Empty' / 'DropItem' / 'Pro…
- 必填：`[]`；全部参数：`['classType', 'name', 'official_fallback_classType', 'libdir', 'official_fallback_template_id', 'template_id', 'official_cfgid', 'official_mod_type', 'owid']`

### `create_prefab_from_preset`
Create, configure, validate and optionally save a prefab from a high-level preset_id.
- 必填：`['preset_id']`；全部参数：`['name', 'save_on_validation_error', 'preset_id', 'accept', 'libdir', 'save', 'owid', 'overrides', 'create_args', 'validate', 'wait_saved']`

### `create_prefab_from_template`
Create a prefab from any native template id or official uprefab resource name, then optionally validate and save it.
- 必填：`['template_id']`；全部参数：`['classType', 'name', 'properties', 'libdir', 'save', 'template_id', 'firstClassId', 'validate', 'folderIdx', 'owid']`

### `create_official_prefab_copy`
Create a map-owned prefab copy from an official uprefab resource name such as cube, desk, smoke, area, or pos.
- 必填：`['resource_name']`；全部参数：`['resource_name', 'name', 'properties', 'libdir', 'save', 'owid', 'validate', 'folderIdx', 'firstClassId']`

### `create_block_prefab`
Create a block prefab using a safe native block template. block_kind accepts basic or model.
- 必填：`[]`；全部参数：`['libdir', 'owid', 'folderIdx', 'properties', 'validate', 'name', 'block_kind', 'save']`

### `create_item_prefab`
Create an item prefab. item_kind accepts mess/tool/bow/projectile_item/food/equipment/gun.
- 必填：`['item_kind']`；全部参数：`['name', 'owid', 'validate', 'properties', 'item_kind', 'folderIdx', 'libdir', 'save']`

### `create_object_prefab`
Create an object-like prefab. object_kind accepts monster/entity/projectile/player.
- 必填：`['object_kind']`；全部参数：`['name', 'properties', 'libdir', 'save', 'owid', 'object_kind', 'validate', 'folderIdx', 'firstClassId']`

### `create_preset_batch`
Create up to 10 preset resources in sequence. Supports prefab and non-prefab presets; no rollback or deletion is performed.
- 必填：`['items']`；全部参数：`['name_prefix', 'items', 'libdir', 'save', 'owid', 'continue_on_error', 'max_items', 'validate', 'allow_open_editor', 'wait_saved', 'accept']`

### `create_asset_from_preset`
Create non-prefab preset resources such as environment packs, materials, effects, scripts, UI projects or AI trees.
- 必填：`['preset_id']`；全部参数：`['step_key', 'step_index', 'libdir', 'asset_names', 'step_args', 'names', 'wait_saved', 'name', 'name_prefix', 'preset_id', 'accept', 'allow_open_editor', 'continue_on_error', 'prefix', 'owid', 'allow_concurrent_async', 'create_args', 'open_editor']`

### `add_node`
Add a node to the prefab. If the prefab has no root yet, omit parent_uuid and the new node becomes the root. Otherwise parent_uuid is required.
- 必填：`['prefab_uuid']`；全部参数：`['owid', 'prefab_uuid', 'node_type', 'name', 'parent_uuid', 'libdir']`

### `remove_node`
Remove a node and its subtree from the prefab (no instance required). If the node is root, the prefab will have no root afterwards.
- 必填：`['prefab_uuid', 'node_uuid', 'confirm']`；全部参数：`['owid', 'prefab_uuid', 'confirm', 'node_uuid', 'libdir']`

### `set_node_props`
Set basic node properties: name and/or active flag.
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['owid', 'prefab_uuid', 'name', 'active', 'node_uuid', 'libdir']`

### `set_transform`
Convenience setter for position/rotation/scale. Requires the node to have a Transform component (will auto-add if missing).
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['owid', 'prefab_uuid', 'position', 'rotation', 'scale', 'node_uuid', 'libdir']`

### `add_component`
Add a component to a node. Default property values are merged automatically. Component name must be one of those returned by list_component_types.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name']`；全部参数：`['owid', 'prefab_uuid', 'component_name', 'node_uuid', 'libdir']`

### `remove_component`
Remove a component from a node by name.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'confirm']`；全部参数：`['owid', 'prefab_uuid', 'component_name', 'confirm', 'node_uuid', 'libdir']`

### `set_property`
Set a property value on a component. Value format depends on the SceneData type (use list_component_types to learn the type).
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name', 'value']`；全部参数：`['owid', 'prefab_uuid', 'value', 'component_name', 'property_name', 'node_uuid', 'libdir']`

### `add_prefab_refer`
Attach a PrefabRefer on a node, pointing to another prefab's root. Rejects self-reference and cycles.
- 必填：`['prefab_uuid', 'node_uuid', 'target_prefab_uuid']`；全部参数：`['owid', 'prefab_uuid', 'target_prefab_uuid', 'node_uuid', 'libdir']`

### `remove_prefab_refer`
Disconnect the PrefabRefer on a node (node remains, only the reference is removed).
- 必填：`['prefab_uuid', 'node_uuid']`；全部参数：`['node_uuid', 'owid', 'libdir', 'prefab_uuid']`

### `array_add_item`
Create one item in a SceneDataArray property. Index is 1-based; omit index to append. For Array<CustomData>, pass value={ member=value } to initialize members.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name']`；全部参数：`['index', 'component_name', 'libdir', 'owid', 'prefab_uuid', 'replace_when_index_equal_size', 'value', 'node_uuid', 'property_name']`

### `array_remove_item`
Remove one item from a SceneDataArray property by 1-based index.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name', 'index']`；全部参数：`['owid', 'prefab_uuid', 'index', 'component_name', 'property_name', 'node_uuid', 'libdir']`

### `array_clear`
Clear all items in a SceneDataArray property.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name']`；全部参数：`['owid', 'prefab_uuid', 'component_name', 'property_name', 'node_uuid', 'libdir']`

### `array_set_item_member`
Set one member on a SceneDataArray item. Mainly for Array<CustomData> fields.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name', 'index', 'member_name', 'value']`；全部参数：`['member_name', 'index', 'component_name', 'libdir', 'owid', 'prefab_uuid', 'property_name', 'value', 'node_uuid', 'extraData']`

### `list_array_items`
List SceneDataArray items for a component property. Use before editing Array<CustomData> properties such as LightingFurniture.gears.
- 必填：`['prefab_uuid', 'node_uuid', 'component_name', 'property_name']`；全部参数：`['owid', 'prefab_uuid', 'component_name', 'property_name', 'node_uuid', 'libdir']`

### `save_prefab`
Serialize the prefab to JSON and write to disk as .uprefab.
- 必填：`['uuid']`；全部参数：`['uuid', 'owid', 'libdir']`

### `open_prefab`
Set the given prefab as curPrefab. Previous curPrefab is saved first.
- 必填：`['uuid']`；全部参数：`['uuid', 'owid', 'libdir']`

### `wait_prefab_saved`
Poll whether a prefab is available in ScenePrefabMgr and resource data after save_prefab. Call it repeatedly after save_prefab if the resource backpack needs a refresh window.
- 必填：`['uuid']`；全部参数：`['uuid', 'owid', 'libdir']`

### `delete_prefab`
Delete a prefab from lib and disk. Destructive; requires confirm=true.
- 必填：`['uuid', 'confirm']`；全部参数：`['uuid', 'owid', 'libdir', 'confirm']`


## 资源 / 配置 / 蓝图 / 批量验收（12）

### `list_map_resources`
List ResourceDataMgr and current-map resources with optional filters. Use this to verify assets created by MCP.
- 必填：`[]`；全部参数：`['name', 'firstClassify', 'name_prefix', 'owner_only', 'assetType', 'asset_kind', 'limit', 'dedupe', 'folderIdx', 'name_contains']`

### `get_resource_info`
Get one resource by uuid/resourceID from ResourceDataMgr or the current map resource table.
- 必填：`['uuid']`；全部参数：`['uuid', 'include_fileData']`

### `delete_resource_asset`
Delete a non-prefab map resource asset. Destructive; requires confirm=true. Prefab deletion is handled by delete_prefab unless allow_prefab=true.
- 必填：`['uuid', 'confirm']`；全部参数：`['uuid', 'confirm', 'allow_prefab', 'safe_name_prefix']`

### `wait_resource_saved`
Poll resource creation/save status. For async create_material_asset/create_effect_asset, pass request_id.
- 必填：`[]`；全部参数：`['request_id', 'name', 'name_prefix', 'uuid', 'limit', 'dedupe', 'asset_kind']`

### `create_config_asset`
Create a map-owned config asset without opening the editor. asset_kind accepts skybox, filter, or emitter.
- 必填：`['asset_kind']`；全部参数：`['name', 'reload', 'include_fileData', 'version', 'asset_kind', 'owid', 'template_index', 'folderIdx', 'properties']`

### `create_effect_asset`
Create a default particle effect asset through UGCResourceServerV3. This is asynchronous; poll wait_resource_saved with the returned request_id.
- 必填：`[]`；全部参数：`['name', 'folderIdx', 'owid']`

### `create_material_asset`
Create a default material asset through UGCResourceServerV3. This is asynchronous; poll wait_resource_saved with the returned request_id.
- 必填：`[]`；全部参数：`['owid', 'name', 'folderIdx', 'material_kind']`

### `create_table_var`
Create (or overwrite by id) a UGC 二维表(table) data variable with N rows, so a UI grid bound to this id (dataId) previews N cells. columns: array of {name,type}; type is CmpEnvEnum.VarType (Number=3/String=4/ItemType=9.…
- 必填：`['id']`；全部参数：`['id', 'name', 'rows', 'scope', 'row_count', 'columns']`

### `list_blueprints`
List UGC blueprints by type, key, name or prefix. This is read-only.
- 必填：`[]`；全部参数：`['name', 'name_contains', 'name_prefix', 'blueprint_type', 'key_contains', 'key_prefix', 'limit', 'key', 'type']`

### `place_blueprint`
Place a loaded UGC blueprint by key or name at explicit block coordinates or in front of the player. Does not delete resources or open editor UI.
- 必填：`[]`；全部参数：`['y', 'name', 'name_contains', 'position', 'replaceAll', 'blueprint_type', 'rotate', 'mirrorX', 'rotateAngle', 'modPath', 'z', 'distance', 'type', 'key', 'x']`

### `run_acceptance_batch`
Run acceptance for an explicit list of prefab/resource items.
- 必填：`['items']`；全部参数：`['include_details', 'owid', 'strict', 'items', 'libdir']`

### `accept_resources_by_prefix`
List resources by name_prefix and run batch acceptance. Prefabs receive prefab checks; other resources receive resource checks.
- 必填：`['name_prefix']`；全部参数：`['dedupe', 'include_non_prefabs', 'name_prefix', 'libdir', 'asset_kind', 'owid', 'strict', 'limit', 'include_prefabs']`


## UI 工程（12）

### `create_ui_project`
Create a map UI project. By default the project is created headlessly; pass open_editor=true to show the UI editor.
- 必填：`[]`；全部参数：`['keep_open', 'name', 'bind_to_scene', 'register_resource', 'auto_add_trigger', 'owid', 'template', 'close_after_create', 'folderIdx', 'open_editor']`

### `add_ui_node`
在指定父节点下新增一个界面元素（ui_type: label/texture/button/input/richtext/progressbar/grid/... 支持别名 text/image）。省略 parent_id 则挂到根节点。可一次传 attrs 初始化属性，也可带 children 子树。
- 必填：`['uiid', 'ui_type']`；全部参数：`['ui_type', 'name', 'parent_id', 'attrs', 'children', 'uiid']`

### `list_ui_component_types`
列出 UI 编辑器支持的所有界面元素类型（名字 / 常量值 / 中文含义），供 add_ui_node 选用。
- 必填：`[]`；全部参数：`[]`

### `list_ui_images`
列出内置 UI 图片资源，供 add_ui_node 的 resId 选用。每张返回 resId(裸数字,直接用于 texture/button)、file(英文文件名,本身即语义如 btn_circle_blue/icon_coin)、desc(中文外观描述)、category。按类别筛：拼按钮用 button、底板用 panel、小图标用 icon、大背景用 background。name_contains 可同时匹配中文名/…
- 必填：`[]`；全部参数：`['limit', 'name_contains', 'category']`

### `get_ui_tree`
返回一个 UI 工程的完整界面节点树（id/name/类型/坐标/尺寸/文字/资源 + 子节点），让 AI 读懂现有布局。
- 必填：`['uiid']`；全部参数：`['uiid']`

### `get_ui_node`
返回单个 UI 节点的详情（类型 + 全部通用属性 + 子节点 id）。
- 必填：`['uiid', 'node_id']`；全部参数：`['node_id', 'uiid']`

### `set_ui_node_props`
批量设置一个节点的通用属性：x / y / width / height / scale / rotation / alpha / visible / name。
- 必填：`['uiid', 'node_id', 'props']`；全部参数：`['props', 'node_id', 'uiid']`

### `set_ui_component_property`
设置节点某个组件属性。文字类：text / fontSize / color({r,g,b}) / textAlign。图片/按钮：resId(图片资源id) / color / flip / scale9Grid。进度条：min/max/value。等等。
- 必填：`['uiid', 'node_id', 'property']`；全部参数：`['value', 'property', 'node_id', 'uiid']`

### `move_ui_node`
把一个节点移动到新的父节点下（可选 index 指定插入位置，0-based）。
- 必填：`['uiid', 'node_id', 'new_parent_id']`；全部参数：`['index', 'new_parent_id', 'node_id', 'uiid']`

### `remove_ui_node`
删除一个 UI 节点及其子树。破坏性操作，需 confirm=true。
- 必填：`['uiid', 'node_id']`；全部参数：`['confirm', 'node_id', 'uiid']`

### `save_ui_project`
保存 UI 工程到磁盘（编辑完必须调用才落盘）。
- 必填：`['uiid']`；全部参数：`['uiid']`

### `create_ui_template_from_node`
把一个 UI 工程里的某个节点(及其整棵子树)保存为『用户模板』(TEMP_USER 库)，返回新模板 id，可直接用作 grid 的 templateId。等价于编辑器里选中节点点『另存为模板』：模板会持久化到 data/customui/template_user，重开工程时自动加载。注意：grid 渲染时复制模板根的第一个子节点，所以要保存为格子模板的节点应是一个 component 容器(里面放按钮/图标/文字)。
- 必填：`['uiid', 'node_id']`；全部参数：`['name', 'node_id', 'uiid']`


## AI 行为树（21）

### `create_ai_tree`
Create an AI behavior tree project. Defaults to headless creation and save; pass open_editor=true to enter the AI editor.
- 必填：`[]`；全部参数：`['owid', 'fromId', 'name', 'libdir', 'open_editor']`

### `list_ai_trees`
List AI behavior-tree projects in the active map library.
- 必填：`[]`；全部参数：`['limit', 'keyword', 'owid', 'offset']`

### `get_ai_tree`
Read the canonical AI tree snapshot and revision.
- 必填：`['tree_uuid']`；全部参数：`['include_schema', 'owid', 'tree_uuid']`

### `save_ai_tree`
Validate and persist an AI tree, then verify every generated sidecar.
- 必填：`['tree_uuid', 'expected_revision']`；全部参数：`['tree_uuid', 'owid', 'strict', 'expected_revision']`

### `validate_ai_tree`
Run read-only structural, schema, reference, and codegen dry-run validation.
- 必填：`['tree_uuid']`；全部参数：`['tree_uuid', 'owid', 'strict', 'revision']`

### `accept_ai_tree`
Return static acceptance status; runtime Actor verification remains separate.
- 必填：`['tree_uuid']`；全部参数：`['tree_uuid', 'owid', 'strict', 'expected_revision']`

### `add_ai_node`
Add one runtime catalog node to a child, decorator, or top relation; omitted or origin position uses automatic layout.
- 必填：`['tree_uuid', 'expected_revision', 'node_type_id', 'relation']`；全部参数：`['relation', 'tree_uuid', 'index', 'position', 'parent_uuid', 'owid', 'node_type_id', 'expected_revision']`

### `remove_ai_node`
Remove a node subtree after reference and revision checks.
- 必填：`['tree_uuid', 'expected_revision', 'node_uuid']`；全部参数：`['tree_uuid', 'owid', 'node_uuid', 'expected_revision']`

### `move_ai_node`
Move a node between validated tree relations; an explicit origin position uses automatic layout.
- 必填：`['tree_uuid', 'expected_revision', 'node_uuid', 'relation']`；全部参数：`['relation', 'tree_uuid', 'index', 'position', 'new_parent_uuid', 'owid', 'node_uuid', 'expected_revision']`

### `get_ai_node`
Read one AI node and its persisted relation metadata.
- 必填：`['tree_uuid', 'node_uuid']`；全部参数：`['tree_uuid', 'node_uuid', 'owid']`

### `get_ai_node_schema`
Get one runtime AI node definition and its parameter schema.
- 必填：`['node_type_id']`；全部参数：`['node_type_id']`

### `list_ai_node_types`
List node definitions from the runtime AIBlockCfgMgr catalog.
- 必填：`[]`；全部参数：`['limit', 'keyword', 'offset', 'category']`

### `set_ai_node_param`
Set a schema-validated literal node parameter.
- 必填：`['tree_uuid', 'expected_revision', 'node_uuid', 'param_key', 'value']`；全部参数：`['tree_uuid', 'value', 'param_key', 'owid', 'node_uuid', 'expected_revision']`

### `bind_ai_node_param`
Bind a node parameter to a blackboard variable or node output.
- 必填：`['tree_uuid', 'expected_revision', 'node_uuid', 'param_key', 'binding']`；全部参数：`['binding', 'tree_uuid', 'param_key', 'owid', 'node_uuid', 'expected_revision']`

### `unbind_ai_node_param`
Remove a parameter binding and restore its schema default or fallback literal.
- 必填：`['tree_uuid', 'expected_revision', 'node_uuid', 'param_key']`；全部参数：`['tree_uuid', 'fallback_value', 'param_key', 'owid', 'node_uuid', 'expected_revision']`

### `create_ai_blackboard_variable`
Create a typed blackboard variable.
- 必填：`['tree_uuid', 'expected_revision', 'var_type', 'name']`；全部参数：`['owid', 'default_value', 'var_type', 'uuid', 'name', 'tree_uuid', 'expected_revision']`

### `list_ai_blackboard_variables`
List blackboard variables and reference locations.
- 必填：`['tree_uuid']`；全部参数：`['owid', 'tree_uuid']`

### `update_ai_blackboard_variable`
Update a blackboard variable name or default value.
- 必填：`['tree_uuid', 'expected_revision', 'variable_uuid']`；全部参数：`['variable_uuid', 'owid', 'var_type', 'default_value', 'name', 'tree_uuid', 'expected_revision']`

### `delete_ai_blackboard_variable`
Delete an unreferenced blackboard variable.
- 必填：`['tree_uuid', 'expected_revision', 'variable_uuid']`；全部参数：`['variable_uuid', 'owid', 'tree_uuid', 'expected_revision']`

### `arrange_ai_tree`
Arrange the currently open AI tree from measured visual node sizes; requires the target AI editor canvas to be ready.
- 必填：`['tree_uuid', 'expected_revision']`；全部参数：`['owid', 'tree_uuid', 'expected_revision']`

### `finalize_ai_tree`
Measure, arrange, validate, and optionally persist an AI tree while its editor canvas is closed.
- 必填：`['tree_uuid', 'expected_revision']`；全部参数：`['owid', 'strict', 'force', 'layout_mode', 'save', 'tree_uuid', 'expected_revision']`


## 技能 / 时间线（20）

### `create_skill_bundle`
Create and validate a Skill bundle.
- 必填：`['skill_name', 'expected_revision']`；全部参数：`['dry_run', 'item_binding', 'expected_revision', 'skill', 'template_id', 'skill_name', 'effect_ids', 'passive_mode', 'timeline_prefix', 'owid', 'timelines']`

### `get_skill_bundle`
Read a Skill and all recursive Timeline dependencies.
- 必填：`['skill_name']`；全部参数：`['skill_name', 'owid']`

### `update_skill_asset`
Apply a domain-specific patch to a Skill asset.
- 必填：`['skill_name', 'expected_revision']`；全部参数：`['dry_run', 'passive_modules', 'active_modules', 'consumptions', 'base_property_patch', 'fork_from_global', 'owid', 'skill_name', 'expected_revision']`

### `validate_skill_bundle`
Validate a persisted or explicit Skill bundle without mutation.
- 必填：`[]`；全部参数：`['strict', 'bundle', 'skill_name', 'owid']`

### `accept_skill_bundle`
Re-read and accept a persisted Skill bundle and item binding.
- 必填：`['skill_name']`；全部参数：`['item_id', 'owid', 'skill_name', 'prefab_id']`

### `delete_skill_bundle`
Delete an unreferenced map-local Skill bundle.
- 必填：`['skill_name', 'expected_bundle_revision', 'confirm']`；全部参数：`['confirm', 'skill_name', 'timeline_ids', 'owid', 'expected_bundle_revision']`

### `list_skill_assets`
List map and global Skill/Timeline assets.
- 必填：`[]`；全部参数：`['asset_type', 'owid']`

### `list_skill_capabilities`
List the supported Skill and Timeline editing surface.
- 必填：`[]`；全部参数：`['owid']`

### `bind_item_skills`
Bind Skills through ItemEdit.addSkills.
- 必填：`['skills', 'mode', 'expected_revision']`；全部参数：`['item_id', 'owid', 'mode', 'skills', 'prefab_id', 'expected_revision']`

### `create_timeline_asset`
Create an empty or explicit Timeline asset.
- 必填：`['timeline_id', 'expected_revision']`；全部参数：`['fork_from_global', 'owid', 'dry_run', 'timeline', 'timeline_id', 'expected_revision']`

### `get_timeline_asset`
Read a Timeline asset.
- 必填：`['timeline_id']`；全部参数：`['timeline_id', 'owid']`

### `update_timeline_asset`
Patch a Timeline asset.
- 必填：`['timeline_id', 'expected_revision', 'patch']`；全部参数：`['fork_from_global', 'owid', 'patch', 'dry_run', 'timeline_id', 'expected_revision']`

### `delete_timeline_asset`
Delete an unreferenced map-local Timeline.
- 必填：`['timeline_id', 'expected_revision', 'confirm']`；全部参数：`['owid', 'timeline_id', 'confirm', 'expected_revision']`

### `add_timeline_node`
Add a Timeline node.
- 必填：`['timeline_id', 'expected_revision', 'node_id', 'node_type']`；全部参数：`['index', 'params', 'container_path', 'fork_from_global', 'timeline_id', 'node_type', 'owid', 'save', 'node_id', 'expected_revision']`

### `move_timeline_node`
Move a Timeline node.
- 必填：`['timeline_id', 'expected_revision', 'node_id']`；全部参数：`['index', 'destination_container_path', 'save', 'fork_from_global', 'owid', 'container_path', 'timeline_id', 'node_id', 'expected_revision']`

### `remove_timeline_node`
Remove a Timeline node.
- 必填：`['timeline_id', 'expected_revision', 'node_id']`；全部参数：`['fork_from_global', 'owid', 'container_path', 'timeline_id', 'expected_revision', 'node_id', 'save']`

### `get_timeline_node`
Read a Timeline node by ID.
- 必填：`['timeline_id', 'node_id']`；全部参数：`['owid', 'node_id', 'timeline_id']`

### `set_timeline_node_params`
Patch Timeline node parameters.
- 必填：`['timeline_id', 'expected_revision', 'node_id', 'params']`；全部参数：`['fork_from_global', 'owid', 'expected_revision', 'timeline_id', 'params', 'container_path', 'node_id', 'save']`

### `list_timeline_node_types`
List supported Timeline node types.
- 必填：`[]`；全部参数：`['kind', 'owid']`

### `get_timeline_node_schema`
Get the schema for a Timeline node type.
- 必填：`['node_type']`；全部参数：`['node_type', 'owid']`


## 脚本 / 触发器 / 场景数据类型（3）

### `create_script_component`
Create a developer script component resource. By default this is headless and writes the default script file.
- 必填：`[]`；全部参数：`['name', 'component_scope', 'attach_to_world', 'uiid', 'run_in_editor', 'code', 'selectType', 'objType', 'run_env', 'owid', 'display_name', 'open_editor']`

### `create_trigger_component`
Create a developer trigger component resource by opening VisualCode. Requires open_editor=true so the trigger project/content can be created.
- 必填：`['open_editor']`；全部参数：`['open_editor', 'owid', 'component_scope', 'objType', 'uiid', 'selectType', 'name', 'display_name']`

### `list_scene_data_types`
List all SceneData* primitive types (Number/Vector3/Color/Enum/Array/...).
- 必填：`[]`；全部参数：`[]`

