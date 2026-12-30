-- ============================================================================
-- MiniWorld MCP Bridge (UGC 3.0 Lua 组件脚本)
-- 用法：粘贴到 UGC 3.0 地图的“世界节点脚本”（创作工具 3.0 -> 右上角创建脚本）。
-- 一次性粘贴后，外部 MCP Server 通过本地文件桥下发指令并读取 JSON 结果。
-- 不注入 DLL、不改内存、不修改区块二进制文件，只调用官方游戏接口。
-- ============================================================================

local Script = {}

local BRIDGE_DIR = "__MW_BRIDGE_DIR__"
local CHANNEL_TOKEN = "__MW_TOKEN__"
local POLL_INTERVAL = tonumber("__MW_POLL_INTERVAL__") or 0.25
local BATCH_PER_TICK = tonumber("__MW_BATCH_PER_TICK__") or 150

if string.find(BRIDGE_DIR, "__MW_", 1, true) then BRIDGE_DIR = nil end
if string.find(CHANNEL_TOKEN, "__MW_", 1, true) then CHANNEL_TOKEN = "mw_default_token" end

local BEACON_FILE = "mw_mcp_beacon.json"
local INDEX_FILE = "cmd_index.json"
local VERSION = "0.1.0"

local state = {
    work_dirs = {},       -- 列表：{ dir=..., backend="io", read=fn, write=fn }
    processed = {},       -- 已处理的指令文件名（防止重复执行）
    tick_count = 0,
    jobs = {},            -- 分帧批量任务队列
    job_order = {},
    job_seq = 0,
    io_report = {},       -- 启动时的 IO 探测报告
    stdio_root = nil,
}

local function pcallRet(fn, ...)
    local res = {pcall(fn, ...)}
    local ok = table.remove(res, 1)
    return ok, res
end

local function safeTypeList(t)
    local out = {}
    if type(t) ~= "table" then return out end
    for k, v in pairs(t) do
        if type(k) == "string" then
            table.insert(out, k .. ":" .. type(v))
        end
    end
    table.sort(out)
    if #out > 250 then
        local trimmed = {}
        for i = 1, 250 do trimmed[i] = out[i] end
        out = trimmed
    end
    return out
end

-- 递归转换为可安全 JSON 编码的数据（防止 userdata/function/环导致 json.encode 报错）
local function toSafe(v, depth, seen)
    local tv = type(v)
    if tv == "string" or tv == "number" or tv == "boolean" then
        return v
    elseif tv == "nil" then
        return nil
    elseif tv == "table" then
        if depth <= 0 then return "<table>" end
        if seen[v] then return "<cycle>" end
        seen[v] = true
        local out = {}
        local count = 0
        for k, val in pairs(v) do
            count = count + 1
            if count > 80 then
                out.__truncated = true
                break
            end
            local key = k
            if type(key) ~= "string" and type(key) ~= "number" then
                key = tostring(key)
            end
            out[key] = toSafe(val, depth - 1, seen)
        end
        seen[v] = nil
        return out
    else
        local ok, s = pcall(tostring, v)
        return ok and s or "<value>"
    end
end

local function encodeJson(tbl)
    local ok, s = pcall(function() return json.encode(tbl) end)
    if ok and type(s) == "string" then return s end
    return "{\"ok\":false,\"done\":true,\"error\":\"json.encode failed\"}"
end

local function decodeJson(s)
    if type(s) ~= "string" or s == "" then return nil end
    local ok, t = pcall(function() return json.decode(s) end)
    if ok and type(t) == "table" then return t end
    return nil
end

local function normPath(p)
    if not p or p == "" then return "" end
    p = string.gsub(tostring(p), "\\", "/")
    p = string.gsub(p, "/+$", "")
    return p
end

local function joinPath(dir, name)
    dir = normPath(dir)
    if dir == "" or dir == "." then return name end
    return dir .. "/" .. name
end

-- ---------------------------------------------------------------------------
-- IO 后端适配（自动探测沙盒开放的文件读写方式）
-- ---------------------------------------------------------------------------
local function makeBackends()
    local backends = {}

    -- 1. Lua 标准 io 库
    if type(io) == "table" and type(io.open) == "function" then
        table.insert(backends, {
            name = "io",
            read = function(path)
                local f = io.open(path, "rb")
                if not f then return nil end
                local ok, data = pcall(function() return f:read("*a") end)
                pcall(function() f:close() end)
                if ok then return data end
                return nil
            end,
            write = function(path, content)
                local f = io.open(path, "wb")
                if not f then return false end
                local ok = pcall(function()
                    f:write(content)
                    if f.flush then f:flush() end
                    f:close()
                end)
                if not ok then pcall(function() f:close() end) end
                return ok
            end,
        })
    end

    -- 2. 沙盒自定义全局绑定 io_open / io_read / io_write / io_close
    if type(io_open) == "function" then
        local function closeH(h)
            if type(io_close) == "function" then pcall(io_close, h) end
            pcall(function() h:close() end)
        end
        table.insert(backends, {
            name = "io_open",
            read = function(path)
                local ok, h = pcall(io_open, path, "rb")
                if not ok or not h then
                    ok, h = pcall(io_open, path, "r")
                end
                if not ok or not h then return nil end
                local data = nil
                if type(io_read) == "function" then
                    local r1, v1 = pcall(io_read, h, "*a")
                    if r1 and type(v1) == "string" then data = v1 end
                    if not data then
                        local r2, v2 = pcall(io_read, h, 65536)
                        if r2 and type(v2) == "string" then data = v2 end
                    end
                end
                if not data then
                    local r3, v3 = pcall(function() return h:read("*a") end)
                    if r3 then data = v3 end
                end
                closeH(h)
                return data
            end,
            write = function(path, content)
                local ok, h = pcall(io_open, path, "wb")
                if not ok or not h then
                    ok, h = pcall(io_open, path, "w")
                end
                if not ok or not h then return false end
                local success = false
                if type(io_write) == "function" then
                    local wok = pcall(io_write, h, content)
                    success = wok
                end
                if not success then
                    success = pcall(function() h:write(content) end)
                end
                closeH(h)
                return success
            end,
        })
    end

    -- 3. 全局 SaveToFile / ReadFromFile
    if type(SaveToFile) == "function" and type(ReadFromFile) == "function" then
        table.insert(backends, {
            name = "SaveToFile",
            read = function(path)
                local ok, s = pcall(ReadFromFile, path)
                if ok and type(s) == "string" then return s end
                return nil
            end,
            write = function(path, content)
                local ok, ret = pcall(SaveToFile, path, content)
                return ok and ret ~= false
            end,
        })
    end

    return backends
end

local function getStdioRootSafe()
    if type(getStdioRoot) == "function" then
        local ok, v = pcall(getStdioRoot)
        if ok and type(v) == "string" and v ~= "" then return normPath(v) end
    end
    return nil
end

local function candidateDirs()
    local dirs, seen = {}, {}
    local function add(d)
        d = normPath(d)
        if d and d ~= "" and not seen[d] then
            seen[d] = true
            table.insert(dirs, d)
        end
    end
    if BRIDGE_DIR then add(BRIDGE_DIR) end
    state.stdio_root = getStdioRootSafe()
    add(".")
    if state.stdio_root then
        add(state.stdio_root)
        add(state.stdio_root .. "/mw_mcp_bridge")
    end
    return dirs
end

local function probeIO()
    local backends = makeBackends()
    state.io_report = {backends_compiled = {}, directories = {}}
    for _, b in ipairs(backends) do table.insert(state.io_report.backends_compiled, b.name) end

    for _, dir in ipairs(candidateDirs()) do
        if type(os_mkdir) == "function" then pcall(os_mkdir, dir) end
        for _, b in ipairs(backends) do
            local testPath = joinPath(dir, "mw_mcp_probe.tmp")
            local marker = "mw_probe_" .. CHANNEL_TOKEN
            local wok, wres = pcall(b.write, testPath, marker)
            if wok and wres then
                local rok, rdata = pcall(b.read, testPath)
                if rok and rdata == marker then
                    table.insert(state.work_dirs, {dir = dir, backend = b.name, read = b.read, write = b.write})
                    table.insert(state.io_report.directories, {dir = dir, backend = b.name, ok = true})
                    break
                end
            else
                table.insert(state.io_report.directories, {dir = dir, backend = b.name, ok = false, err = tostring(wres)})
            end
        end
    end
end

local function writeBeacons()
    local names = {}
    for _, w in ipairs(state.work_dirs) do table.insert(names, w.dir .. "(" .. w.backend .. ")") end
    local beacon = {
        token = CHANNEL_TOKEN,
        version = VERSION,
        backend = #state.work_dirs > 0 and state.work_dirs[1].backend or "none",
        stdio_root = state.stdio_root,
        work_dirs = names,
        poll_interval = POLL_INTERVAL,
        tick = state.tick_count,
    }
    local payload = encodeJson(beacon)
    for _, w in ipairs(state.work_dirs) do
        pcall(w.write, joinPath(w.dir, BEACON_FILE), payload)
    end
end

-- ---------------------------------------------------------------------------
-- 游戏内动作实现（全部官方 API，pcall 保护）
-- ---------------------------------------------------------------------------
local function resolveObjId(target)
    if target == nil or target == "host_player" or target == "host" or target == 0 then
        local ok, uin = pcall(function() return Player:GetHostUin() end)
        if ok then return uin end
        return nil
    end
    return tonumber(target) or target
end

local function getModelComp(objId)
    local ok, obj = pcall(function() return GameObject:FindObject(objId) end)
    if not ok or not obj then return nil, "FindObject failed for " .. tostring(objId) end
    local ok2, mc = pcall(function() return obj:GetComponent("Model") end)
    if not ok2 or not mc then return nil, "Model component missing for " .. tostring(objId) end
    return mc, nil
end

local actions = {}

function actions.ping(p, work)
    local uin = nil
    pcall(function() uin = Player:GetHostUin() end)
    return {
        pong = true,
        version = VERSION,
        backend = work.backend,
        bridge_dir = work.dir,
        host_uin = uin,
        stdio_root = state.stdio_root,
        work_dir_count = #state.work_dirs,
    }
end

function actions.probe(p, work)
    local globals_sample = safeTypeList(_G)
    local watch = {
        "io", "io_open", "io_write", "io_read", "getStdioRoot", "SaveToFile", "ReadFromFile",
        "dofile", "loadpackage", "callLuaString", "Mod", "Item", "Actor", "Model", "GameObject",
        "Player", "Block", "World", "CustomModelMgr", "ImportCustomModelMgr", "importResModelZip",
        "json", "NetService",
    }
    local found = {}
    for _, k in ipairs(watch) do found[k] = type(_G[k]) end
    local stdio_root, uin = nil, nil
    pcall(function() stdio_root = getStdioRoot and getStdioRoot() or nil end)
    pcall(function() uin = Player:GetHostUin() end)
    return {
        backend = work.backend,
        bridge_dir = work.dir,
        stdio_root = stdio_root,
        io_report = state.io_report,
        globals_types = found,
        globals_sample = globals_sample,
        host_uin = uin,
    }
end

function actions.lua(p, work)
    local code = tostring(p.code or "")
    local loader = loadstring or load
    if type(loader) ~= "function" then return {success = false, error = "loadstring/load not available"} end
    local okCompile, chunkOrErr = pcall(loader, code)
    if not okCompile or type(chunkOrErr) ~= "function" then
        return {success = false, error = "compile error: " .. tostring(chunkOrErr)}
    end
    local res = {pcall(chunkOrErr)}
    local ok = table.remove(res, 1)
    if not ok then
        return {success = false, error = tostring(res[1])}
    end
    local safeRes = {}
    for i, v in ipairs(res) do safeRes[i] = toSafe(v, 4, {}) end
    return {success = true, results = safeRes}
end

function actions.player_pos(p, work)
    local id = resolveObjId(p.target)
    local ok1, pos = pcall(function() return Actor:GetPosition(id) end)
    if ok1 and pos ~= nil then return {target = id, pos = toSafe(pos, 3, {})} end
    local ok2, pos2 = pcall(function() return Player:GetPosition(id) end)
    if ok2 then return {target = id, pos = toSafe(pos2, 3, {})} end
    return {target = id, pos = nil, error = "position query failed"}
end

function actions.teleport(p, work)
    local id = resolveObjId(p.target)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local tries = {
        {"Player:SetPosition(id,x,y,z)", function() return Player:SetPosition(id, x, y, z) end},
        {"Player:SetPosition(id,vec)", function() return Player:SetPosition(id, {x = x, y = y, z = z}) end},
        {"Actor:SetPosition(id,x,y,z)", function() return Actor:SetPosition(id, x, y, z) end},
        {"Actor:SetPosition(id,vec)", function() return Actor:SetPosition(id, {x = x, y = y, z = z}) end},
    }
    local log = {}
    for _, t in ipairs(tries) do
        local ok, ret = pcall(t[2])
        table.insert(log, {t[1], ok = ok, ret = toSafe(ret, 2, {})})
        if ok and ret ~= false then return {success = true, method = t[1], x = x, y = y, z = z} end
    end
    return {success = false, attempts = log}
end

function actions.set_model(p, work)
    local id = resolveObjId(p.target)
    local list = {}
    if type(p.candidates) == "table" then
        for _, m in ipairs(p.candidates) do
            if type(m) == "string" and m ~= "" then table.insert(list, m) end
        end
    end
    if type(p.model) == "string" and p.model ~= "" then table.insert(list, p.model) end
    if #list == 0 then return {success = false, error = "no model or candidates given"} end

    local method = p.method or "auto"
    local enableCustom = p.enable_custom ~= false
    local attempts = {}

    -- 第一轮：优先用返回明确布尔的 Actor:ChangeCustomModel 遍历所有候选，找到真正能用的模型串
    if method == "actor" or method == "auto" then
        for _, m in ipairs(list) do
            local ok, ret = pcall(function() return Actor:ChangeCustomModel(id, m) end)
            table.insert(attempts, {method = "Actor:ChangeCustomModel", model_str = m, ok = ok, ret = toSafe(ret, 2, {})})
            if ok and ret ~= false then
                return {success = true, method = "Actor:ChangeCustomModel", model_str = m, objid = id, attempts = attempts}
            end
        end
    end

    -- 第二轮：再走 Model 组件 SetModel（官方不开放返回槽，提交无异常即视为已提交）
    if method == "component" or method == "auto" then
        for _, m in ipairs(list) do
            local mc, err = getModelComp(id)
            if mc then
                if enableCustom then pcall(function() mc:SetCustomModel(true) end) end
                local ok, ret = pcall(function() return mc:SetModel(m) end)
                local ok2, cur = pcall(function() return mc:GetModel() end)
                table.insert(attempts, {method = "Model:SetModel", model_str = m, ok = ok, ret = toSafe(ret, 2, {}), current = toSafe(cur, 2, {})})
                if ok then
                    return {
                        success = true,
                        method = "Model:SetModel",
                        model_str = m,
                        objid = id,
                        current_model = ok2 and toSafe(cur, 2, {}) or nil,
                        note = "SetModel 已提交；资源异步加载，可稍后调用 mw_lua_exec 查询 GetModel() 确认渲染",
                        attempts = attempts,
                    }
                end
            else
                table.insert(attempts, {method = "Model:SetModel", model_str = m, ok = false, err = err})
            end
        end
    end
    return {success = false, attempts = attempts}
end

function actions.attach_model(p, work)
    local id = resolveObjId(p.target)
    local mc, err = getModelComp(id)
    if not mc then return {success = false, error = err} end
    local model = tostring(p.model or "")
    if model == "" then return {success = false, error = "model required"} end

    if p.bone_name ~= nil and tostring(p.bone_name) ~= "" then
        local pos = type(p.pos) == "table" and p.pos or {x = 0, y = 0, z = 0}
        local scale = type(p.scale) == "table" and p.scale or {x = 1, y = 1, z = 1}
        local rot = type(p.rotate) == "table" and p.rotate or {x = 0, y = 0, z = 0}
        local partName = p.part_name and tostring(p.part_name) or nil
        local ok, r = pcall(function()
            mc:AddAnchorMeshItemForTrigger(model, tostring(p.bone_name), pos, scale, rot, partName)
            return true
        end)
        return {success = ok and r == true, method = "AddAnchorMeshItemForTrigger", model_str = model, bone_name = p.bone_name}
    end

    local anchorId = tonumber(p.anchor_id) or 0
    local partType = tonumber(p.part_type) or 0
    local ok, num = pcall(function() return mc:AddAnchorMeshItemWithParam(model, anchorId, partType) end)
    return {success = ok and type(num) == "number" and num > 0, method = "AddAnchorMeshItemWithParam", count = ok and num or 0, model_str = model, anchor_id = anchorId}
end

function actions.remove_model_part(p, work)
    local id = resolveObjId(p.target)
    local mc, err = getModelComp(id)
    if not mc then return {success = false, error = err} end
    if p.part_name then
        local ok = pcall(function() mc:RemoveAnchorMeshItemByName(tostring(p.part_name)) end)
        return {success = ok, by = "part_name"}
    elseif p.bone_name then
        local ok = pcall(function() mc:RemoveAnchorMeshItemByBoneName(tostring(p.bone_name)) end)
        return {success = ok, by = "bone_name"}
    else
        local idx = tonumber(p.index) or 1
        local ok = pcall(function() mc:RemoveAnchorMeshItem(idx) end)
        return {success = ok, by = "index", index = idx}
    end
end

function actions.play_anim(p, work)
    local id = resolveObjId(p.target)
    local tag = tostring(p.anim or "")
    local speed = tonumber(p.speed) or 1
    local isLoop = p.loop == true
    local mc = getModelComp(id)
    if mc then
        local ok = pcall(function() mc:PlayAni(tag, speed, isLoop) end)
        if ok then return {success = true, method = "Model:PlayAni", anim = tag} end
    end
    local ok2 = pcall(function() Actor:PlayAnim(id, tag) end)
    return {success = ok2, method = "Actor:PlayAnim", anim = tag}
end

function actions.recover_model(p, work)
    local id = resolveObjId(p.target)
    local ok, ret = pcall(function() return Actor:RecoverinitialModel(id) end)
    return {success = ok and ret ~= false, ret = toSafe(ret, 2, {})}
end

function actions.spawn_prefab(p, work)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local num = tonumber(p.num) or 1
    local trigger = p.trigger == true
    local worldId = p.world_id and tonumber(p.world_id) or nil

    -- 字符串预制 ID（r1_... 等）：走 CreatePrefabInst 创建单实例
    if type(p.prefab_id) == "string" and not tonumber(p.prefab_id) then
        local out = {}
        for i = 1, num do
            local ok, obj = pcall(function() return GameObject:CreatePrefabInst(p.prefab_id, worldId, x, y, z, trigger) end)
            if ok and obj then
                local okId, oid = pcall(function() return obj:GetId() end)
                table.insert(out, okId and oid or tostring(obj))
            end
        end
        return {success = #out > 0, method = "GameObject:CreatePrefabInst", objids = out}
    end

    local prefabId = tonumber(p.prefab_id) or p.prefab_id
    if p.asset_id and type(Mod) == "table" and type(Mod.GetCfgIdByAssetId) == "function" then
        local okA, cfg = pcall(function() return Mod:GetCfgIdByAssetId(tostring(p.asset_id)) end)
        if okA and cfg then prefabId = cfg end
    end
    local objType = p.object_type
    if type(objType) == "string" and type(ObjType) == "table" then objType = ObjType[objType] or tonumber(objType) end
    objType = tonumber(objType) or (type(ObjType) == "table" and ObjType.Mob) or 1

    local ok, objs = pcall(function() return GameObject:CreatePrefab(objType, prefabId, x, y, z, num, trigger, worldId) end)
    local ids = {}
    if ok and type(objs) == "table" then
        for _, o in ipairs(objs) do
            if type(o) == "number" then
                table.insert(ids, o)
            else
                local okId, oid = pcall(function() return o:GetId() end)
                table.insert(ids, okId and oid or tostring(o))
            end
        end
    end
    return {success = ok and #ids > 0, method = "GameObject:CreatePrefab", object_type = objType, prefab_id = prefabId, objids = ids}
end

-- 分帧方块建造队列
local function runBlockJobs()
    for _, jid in ipairs(state.job_order) do
        local job = state.jobs[jid]
        if job and not job.finished then
            local endIdx = math.min(job.cursor + job.per_tick - 1, #job.blocks)
            while job.cursor <= endIdx do
                local b = job.blocks[job.cursor]
                local ok, ret = pcall(function()
                    return Block:PlaceBlock(b.blockid or job.blockid or 605, b.x, b.y, b.z, b.face or job.face or 0, b.color or job.color or -1, b.worldId or job.world_id, false)
                end)
                job.done = job.done + 1
                if not ok or ret == false then
                    job.failed = job.failed + 1
                    if not job.first_error then job.first_error = ok and "PlaceBlock returned false" or tostring(ret) end
                end
                job.cursor = job.cursor + 1
            end
            if job.cursor > #job.blocks then
                job.finished = true
            end
        end
    end
end

function actions.place_blocks(p, work)
    local list = {}
    local function pushOne(x, y, z, blockid, color, face)
        table.insert(list, {x = x, y = y, z = z, blockid = blockid, color = color, face = face})
    end
    if type(p.blocks) == "table" then
        for _, b in ipairs(p.blocks) do
            if type(b) == "table" and b.x and b.y and b.z then
                pushOne(tonumber(b.x), tonumber(b.y), tonumber(b.z), b.blockid or b.id, b.color, b.face)
            end
        end
    elseif type(p.box) == "table" then
        local bx = p.box
        local x1, x2 = math.min(bx.x1, bx.x2), math.max(bx.x1, bx.x2)
        local y1, y2 = math.min(bx.y1, bx.y2), math.max(bx.y1, bx.y2)
        local z1, z2 = math.min(bx.z1, bx.z2), math.max(bx.z1, bx.z2)
        local maxCount = tonumber(p.max_count) or 200000
        for x = x1, x2 do
            for y = y1, y2 do
                for z = z1, z2 do
                    if #list >= maxCount then break end
                    pushOne(x, y, z, bx.blockid, bx.color, bx.face)
                end
            end
        end
    end
    if #list == 0 then return {success = false, error = "empty blocks"} end

    state.job_seq = state.job_seq + 1
    local jobId = tostring(state.job_seq) .. "_" .. tostring(math.floor(os.clock() * 1000))
    state.jobs[jobId] = {
        id = jobId, blocks = list, cursor = 1, done = 0, failed = 0,
        per_tick = tonumber(p.batch_per_tick) or BATCH_PER_TICK,
        blockid = p.blockid or 605, color = p.color, face = p.face, world_id = p.world_id,
        finished = false,
    }
    table.insert(state.job_order, jobId)
    if #state.job_order > 64 then table.remove(state.job_order, 1) end
    return {success = true, job_id = jobId, total = #list, queued = true}
end

function actions.job_status(p, work)
    local j = state.jobs[tostring(p.job_id or "")]
    if not j then return {found = false} end
    return {found = true, job_id = j.id, total = #j.blocks, done = j.done, failed = j.failed, finished = j.finished, first_error = j.first_error}
end

function actions.item_add_part(p, work)
    local instId = tonumber(p.inst_id) or p.inst_id
    local partName = tostring(p.part_name or "part1")
    local boneName = tostring(p.bone_name or "muzzle")
    local modelStr = tostring(p.model or "")
    local offset = type(p.offset) == "table" and p.offset or {x = 0, y = 0, z = 0}
    local rot = type(p.rot) == "table" and p.rot or {x = 0, y = 0, z = 0}
    local scale = type(p.scale) == "table" and p.scale or {x = 1, y = 1, z = 1}
    local ok1, ret1 = pcall(function() return Item:AddSubModelPart(instId, partName, boneName, modelStr, offset, rot, scale) end)
    if ok1 then return {success = ret1 ~= false, method = "Item:AddSubModelPart(vec)", ret = toSafe(ret1, 2, {})} end
    local ok2, ret2 = pcall(function() return Item:AddSubModelPart(instId, partName, boneName, modelStr) end)
    return {success = ok2 and ret2 ~= false, method = "Item:AddSubModelPart(basic)", ret = toSafe(ret2, 2, {})}
end

function actions.item_del_part(p, work)
    local instId = tonumber(p.inst_id) or p.inst_id
    local key = p.part_name or p.index or 1
    local ok, ret = pcall(function() return Item:DeleteSubModelPart(instId, key) end)
    return {success = ok and ret ~= false, ret = toSafe(ret, 2, {})}
end

function actions.notify(p, work)
    local msg = tostring(p.msg or "Hello from MiniWorld MCP")
    local ok = pcall(function() Chat:SendSystemMsg(msg) end)
    return {success = ok, msg = msg}
end

-- 探测 Lua 运行时是否有内部模型导入函数绑定
function actions.probe_import_bindings(p, work)
    local names = {
        "importResModelZip", "ImportModel2Client", "ImportCustomModel", "ImportModelUploadHelper",
        "LoadModelFromFile", "LoadObjModel", "LoadFbxModel", "importResModel",
    }
    local found = {}
    local sources = {{"_G", _G}}
    local okW, w = pcall(GetWorld)
    if okW and type(w) == "table" then table.insert(sources, {"GetWorld()", w}) end
    for _, pair in ipairs(sources) do
        local label, tbl = pair[1], pair[2]
        for _, n in ipairs(names) do
            local okF, f = pcall(function() return tbl[n] end)
            if okF and type(f) == "function" then table.insert(found, label .. "." .. n) end
        end
        for _, sub in ipairs({"CustomModelMgr", "ImportCustomModelMgr", "FullyCustomModelMgr"}) do
            local okS, s = pcall(function() return tbl[sub] end)
            if okS and type(s) == "table" then
                for _, n in ipairs(names) do
                    local okF, f = pcall(function() return s[n] end)
                    if okF and type(f) == "function" then table.insert(found, label .. "." .. sub .. "." .. n) end
                end
            end
        end
    end
    return {found = found, hint = "若 found 非空，可尝试用 mw_lua_exec 调用对应函数并传入模型 zip 路径；否则用 mw_model_import_auto 走 UI 全自动导入。"}
end

-- ============================================================================
-- 底层坐标与 FGUI 引擎内 UI 驱动
-- 坐标空间定义（所有接口显式标注，杜绝 DPI/边框/分辨率混淆）：
--   fgui       : FGUI 根节点逻辑坐标（GRoot 内部单位，0,0 为根左上角）
--   client_px  : Win32 客户区物理像素（不含标题栏/边框，截图与点击 1:1 对应）
--   screen_px  : Windows 屏幕物理像素（多显示器可为负值）
--   world      : 游戏三维世界浮点坐标（Y 向上，角色脚底高度基准）
--   block      : 方块格整数索引（格中心 world = bx+0.5, by+0.5, bz+0.5）
-- ============================================================================

local unpack_ = unpack or table.unpack
state.ui_epoch = 0
state.ui_uid_seq = 0
state.ui_uid_meta = {}
state.overlay_nodes = {}
state.axis_markers = {}

local function safeIndex(obj, key)
    if obj == nil then return nil end
    local ok, v = pcall(function() return obj[key] end)
    if ok then return v end
    return nil
end

-- 同时兼容 tolua cobj（冒号 self 调用）、纯 Lua 类方法、以及无 self 函数绑定
local function callMethod(obj, name, ...)
    local fn = safeIndex(obj, name)
    if type(fn) ~= "function" then return false end
    local n = select("#", ...)
    local args = {...}
    local ok, a, b, c, d = pcall(function() return fn(obj, unpack_(args, 1, n)) end)
    if ok then return true, a, b, c, d end
    local ok2, a2, b2, c2, d2 = pcall(function() return fn(unpack_(args, 1, n)) end)
    if ok2 then return true, a2, b2, c2, d2 end
    return false
end

local function ptXY(p, extraY)
    if type(p) == "number" and type(extraY) == "number" then return p, extraY end
    if p == nil then return nil, nil end
    local x = safeIndex(p, "x"); if x == nil then x = safeIndex(p, "X") end
    local y = safeIndex(p, "y"); if y == nil then y = safeIndex(p, "Y") end
    if type(x) == "number" and type(y) == "number" then return x, y end
    local ok, gx, gy = callMethod(p, "getX")
    local ok2, gy2 = callMethod(p, "getY")
    if ok and ok2 and type(gx) == "number" and type(gy2) == "number" then return gx, gy2 end
    return nil, nil
end

local function pt3XYZ(p, py, pz)
    if type(p) == "number" and type(py) == "number" then return p, py, pz or 0 end
    if type(p) ~= "table" and type(p) ~= "userdata" then return nil end
    local x = safeIndex(p, "x") or safeIndex(p, "X")
    local y = safeIndex(p, "y") or safeIndex(p, "Y")
    local z = safeIndex(p, "z") or safeIndex(p, "Z")
    if type(x) == "number" and type(y) == "number" and type(z) == "number" then return x, y, z end
    return nil
end

local function normalizeRootObj(g)
    if g == nil then return nil end
    if safeIndex(g, "getObjByPos") ~= nil or safeIndex(g, "getChildAt") ~= nil or safeIndex(g, "getSize") ~= nil then
        return g
    end
    local ok, inst = callMethod(g, "getInstance")
    if ok and inst ~= nil then return inst end
    return g
end

local function fguiRoots(rootSelector)
    local roots, seen = {}, {}
    local names = {}
    if rootSelector and rootSelector ~= "" and rootSelector ~= "all" then
        names = {tostring(rootSelector)}
        local map = {groot = "GRoot", root = "GRoot"}
        if map[names[1]] then table.insert(names, map[names[1]]) end
    else
        names = {"GRoot", "miniuiscene", "fgui"}
    end
    for _, gn in ipairs(names) do
        local g = safeIndex(_G, gn)
        local r = normalizeRootObj(g)
        if r ~= nil then
            local key = tostring(r)
            if not seen[key] then
                seen[key] = true
                local label = gn == "GRoot" and "groot" or gn
                table.insert(roots, {name = label, obj = r})
            end
        end
    end
    return roots
end

local function rootWH(r)
    local ok, w = callMethod(r.obj, "getWidth")
    local ok2, h = callMethod(r.obj, "getHeight")
    w = tonumber(ok and w or nil); h = tonumber(ok2 and h or nil)
    if w and h then return w, h end
    local oks, s, sy = callMethod(r.obj, "getSize")
    if oks and s ~= nil then
        local sx, sy2 = ptXY(s, sy)
        if sx then return sx, sy2 end
    end
    return tonumber(safeIndex(r.obj, "width")) or tonumber(safeIndex(r.obj, "w")),
           tonumber(safeIndex(r.obj, "height")) or tonumber(safeIndex(r.obj, "h"))
end

local function nodeWH(node)
    local ok, w = callMethod(node, "getWidth")
    local ok2, h = callMethod(node, "getHeight")
    w = tonumber(ok and w or nil); h = tonumber(ok2 and h or nil)
    if w and h then return w, h end
    local oks, s, sy = callMethod(node, "getSize")
    if oks and s ~= nil then
        local sx, sy2 = ptXY(s, sy)
        if sx then return sx, sy2 end
    end
    return tonumber(safeIndex(node, "width")) or tonumber(safeIndex(node, "w")),
           tonumber(safeIndex(node, "height")) or tonumber(safeIndex(node, "h"))
end

local function childCount(node)
    local ok, n = callMethod(node, "getNumChildren")
    if ok and type(n) == "number" then return n, "method" end
    local cnt = safeIndex(node, "numChildren")
    if type(cnt) == "number" then return cnt, "method" end
    local kids = safeIndex(node, "children")
    if type(kids) == "table" then return #kids, "array" end
    return 0, "none"
end

local function childAt(node, i, mode)
    if mode == "array" then
        local kids = safeIndex(node, "children")
        if type(kids) == "table" then return kids[i + 1] end
        return nil
    end
    local ok, c = callMethod(node, "getChildAt", i)
    if ok then return c end
    return nil
end

local function nodeText(node)
    local ok, t = callMethod(node, "getText")
    if ok and type(t) == "string" and t ~= "" then return t end
    local ok2, t2 = callMethod(node, "getTitle")
    if ok2 and type(t2) == "string" and t2 ~= "" then return t2 end
    local f1 = safeIndex(node, "text")
    if type(f1) == "string" and f1 ~= "" then return f1 end
    local f2 = safeIndex(node, "title")
    if type(f2) == "string" then return f2 end
    return ""
end

local function nodeName(node)
    local ok, n = callMethod(node, "getName")
    if ok and type(n) == "string" and n ~= "" then return n end
    local s = safeIndex(node, "name")
    if type(s) == "string" then return s end
    return ""
end

local function nodeClass(node)
    local s = tostring(node)
    local short = string.match(s, "([%w_]+):?%s*0x") or string.match(s, "^([%w_%.]+)")
    if short and not string.match(short, "^table$") and not string.match(short, "^userdata$") then return short end
    local c = safeIndex(node, "cls") or safeIndex(node, "className") or safeIndex(node, "_cls")
    if type(c) == "string" and c ~= "" then return c end
    return "GObject"
end

local function nodeGlobalRect(node)
    local w, h = nodeWH(node)
    w = w or 0; h = h or 0
    local okL, lx, ly = callMethod(node, "localToGlobal", {x = 0, y = 0})
    local gx, gy = nil, nil
    if okL then gx, gy = ptXY(lx, ly) end
    if not gx then
        local okL2, lx2, ly2 = callMethod(node, "localToGlobal", 0, 0)
        if okL2 then gx, gy = ptXY(lx2, ly2) end
    end
    if not gx then
        local okP, lg, lgy = callMethod(node, "getLogicalGlobalPos")
        if okP then gx, gy = ptXY(lg, lgy) end
    end
    if not gx then
        gx, gy = 0, 0
        local cur, depth = node, 0
        while cur ~= nil and depth < 64 do
            local _, x = callMethod(cur, "getX")
            local _, y = callMethod(cur, "getY")
            if type(x) ~= "number" then x = tonumber(safeIndex(cur, "x")) or 0 end
            if type(y) ~= "number" then y = tonumber(safeIndex(cur, "y")) or 0 end
            gx = gx + x; gy = gy + y
            local okP, parent = callMethod(cur, "getParent")
            cur = (okP and parent) or safeIndex(cur, "parent")
            depth = depth + 1
        end
    end
    return {x = gx, y = gy, w = w, h = h, cx = gx + w * 0.5, cy = gy + h * 0.5}
end

local function nodeVisible(node)
    local ok, v = callMethod(node, "isVisible")
    if ok and type(v) == "boolean" then return v end
    local vis = safeIndex(node, "visible")
    if type(vis) == "boolean" then return vis end
    return true
end

local GUARD_WORDS = {"购买", "充值", "支付", "删除", "发布", "退出", "分享", "解散", "举报", "清空", "销毁", "覆盖"}
local GUARD_METHODS = {"delete", "remove", "destroy", "buy", "pay", "quit", "exit", "clear", "reset", "cover"}

local function needsConfirmForText(text)
    for _, w in ipairs(GUARD_WORDS) do
        if string.find(text or "", w, 1, true) then return true, w end
    end
    return false, nil
end

local function buildNodeInfo(node, rootName, indices, depth, interactiveFilter)
    local rect = nodeGlobalRect(node)
    local name = nodeName(node)
    local text = nodeText(node)
    local cls = nodeClass(node)
    local vis = nodeVisible(node)
    local touchable = safeIndex(node, "touchable")
    local interactive = (touchable == true) or string.find(cls, "Button", 1, true) ~= nil
        or string.find(cls, "TextInput", 1, true) ~= nil or (text ~= "")
    local seg = tostring(indices[#indices] or 0)
    local path = rootName
    for _, idx in ipairs(indices) do path = path .. "/" .. tostring(idx) end
    local include = (not interactiveFilter) or interactive or text ~= ""
    local info = nil
    if include then
        state.ui_uid_seq = state.ui_uid_seq + 1
        local uid = "u" .. tostring(state.ui_uid_seq)
        state.ui_uid_meta[uid] = {path = path, name = name, kind = "fgui_node"}
        info = {
            ref = uid, path = path, name = name, cls = cls, text = text,
            visible = vis, interactive = interactive, depth = depth,
            rect = {x = rect.x, y = rect.y, w = rect.w, h = rect.h},
            center = {x = rect.cx, y = rect.cy},
            root = rootName,
        }
    end
    return info, include
end

local function walkFGUIRoot(rootInfo, opts, out, budget)
    local maxDepth = opts.max_depth or 6
    local maxNodes = opts.max_nodes or 250
    local interactiveFilter = opts.filter == "interactive"
    local n = 0
    local function visit(node, indices, depth)
        if n >= budget.left or #out >= maxNodes then
            budget.truncated = true
            return
        end
        n = n + 1
        budget.left = budget.left - 1
        local info, include = buildNodeInfo(node, rootInfo.name, indices, depth, interactiveFilter)
        if include and info then table.insert(out, info) end
        if depth < maxDepth then
            local cnt, mode = childCount(node)
            for i = 0, cnt - 1 do
                if #out >= maxNodes or budget.left <= 0 then
                    budget.truncated = true
                    break
                end
                local child = childAt(node, i, mode)
                if child ~= nil then
                    local nextIdx = {}
                    for j = 1, #indices do nextIdx[j] = indices[j] end
                    table.insert(nextIdx, i)
                    visit(child, nextIdx, depth + 1)
                end
            end
        end
    end
    visit(rootInfo.obj, {}, 0)
    return n
end

local function collectLivePaths(opts)
    -- 收集 引用元数据(uid -> path) 供 STALE_REF 校验使用，绝不长期缓存 userdata 指针以防引擎悬空引用崩溃
    local out = {}
    local budget = {left = opts.max_scan or 20000, truncated = false}
    for _, r in ipairs(fguiRoots(opts.root)) do
        walkFGUIRoot(r, {max_depth = opts.max_depth or 16, max_nodes = opts.max_nodes or 2000}, out, budget)
        if #out == 0 then
            -- walkFGUIRoot 已写 meta；此处补收集 uid 路径列表
        end
    end
    local uidList = {}
    for uid, meta in pairs(state.ui_uid_meta) do table.insert(uidList, {uid = uid, path = meta.path, name = meta.name}) end
    return uidList, out
end

local function resolveUINode(target)
    if target == nil then return nil, "STALE_REF", "missing target ref or path" end
    if type(target) ~= "table" then return nil, "INVALID_PARAMS", "target must be {ref?, path?} object" end
    local path = target.path
    local ref = target.ref
    if path == nil and ref ~= nil and state.ui_uid_meta[tostring(ref)] then
        path = state.ui_uid_meta[tostring(ref)].path
    end
    if type(path) ~= "string" or path == "" then return nil, "STALE_REF", "target missing path/ref; call ui_find or ui_snapshot first" end

    -- 解析形如 "groot/0/2/1" 的路径，从当前活着的根重新走节点树（不使用缓存的 C++ 对象指针）
    local segs = {}
    for s in string.gmatch(path, "[^/]+") do table.insert(segs, s) end
    local rootName = table.remove(segs, 1)
    local roots = fguiRoots(rootName)
    local root = roots[1]
    if not root or root.name ~= rootName then return nil, "STALE_REF", "root " .. tostring(rootName) .. " no longer available" end
    local node = root.obj
    for _, s in ipairs(segs) do
        local idx = tonumber(s)
        if not idx then return nil, "INVALID_PARAMS", "invalid path segment " .. tostring(s) end
        local cnt, mode = childCount(node)
        if idx < 0 or idx >= cnt then return nil, "STALE_REF", "child index " .. tostring(idx) .. " out of range (count=" .. tostring(cnt) .. ")" end
        node = childAt(node, idx, mode)
        if node == nil then return nil, "STALE_REF", "child node vanished at " .. path end
    end
    if ref ~= nil and state.ui_uid_meta[tostring(ref)] then
        local expected = state.ui_uid_meta[tostring(ref)]
        if expected.name and expected.name ~= "" then
            local nowName = nodeName(node)
            if nowName ~= expected.name then
                return nil, "STALE_REF", "node identity changed at " .. path .. " (expected " .. expected.name .. ", got " .. nowName .. ")"
            end
        end
    end
    return node, nil, nil
end

function actions.ui_probe(p, work)
    local caps = {}
    local rootsInfo = {}
    for _, r in ipairs(fguiRoots("all")) do
        local w, h = rootWH(r)
        local procOk, proc = callMethod(r.obj, "getInputProcessor")
        table.insert(rootsInfo, {
            name = r.name, w = w, h = h,
            has_getObjByPos = type(safeIndex(r.obj, "getObjByPos")) == "function",
            has_rootToWorld = type(safeIndex(r.obj, "rootToWorld")) == "function",
            simulateClick = procOk and proc ~= nil and type(safeIndex(proc, "simulateClick")) == "function" or false,
        })
    end
    local function hasFn(tbl, k)
        local t = safeIndex(_G, tbl)
        return type(safeIndex(t, k)) == "function"
    end
    caps.fgui_roots = #rootsInfo
    caps.snapshot_global = type(safeIndex(_G, "Snapshot")) ~= "nil"
    caps.ccUtils = type(safeIndex(_G, "ccUtils")) ~= "nil"
    caps.UGCGetInst = type(safeIndex(_G, "UGCGetInst")) == "function"
    caps.GetInst = type(safeIndex(_G, "GetInst")) == "function"
    caps.require = type(safeIndex(_G, "require")) == "function"
    caps.MiniUIManager = type(safeIndex(_G, "MiniUIManager")) ~= "nil"
    caps.camera_global = type(safeIndex(_G, "Camera")) ~= "nil"

    local mgrs = {}
    if caps.UGCGetInst or caps.GetInst then
        local fnName = caps.UGCGetInst and "UGCGetInst" or "GetInst"
        local getFn = _G[fnName]
        for _, mn in ipairs({"ResourceDataMgr", "UGCMapResourceMgr", "ComponentsMgr", "ScenePrefabMgr"}) do
            local ok, m = pcall(function() return getFn(mn) end)
            mgrs[mn] = (ok and m ~= nil) and "available" or "unavailable"
        end
    end

    local projMethods = {}
    local cam = safeIndex(_G, "Camera")
    if cam ~= nil then
        for _, m in ipairs({"WorldToUIPoint", "WorldToViewportPoint", "ViewportPointToRay"}) do
            projMethods["Camera:" .. m] = type(safeIndex(cam, m)) == "function"
        end
    end

    return {
        success = true, caps = caps, roots = rootsInfo, managers = mgrs, camera_projection_methods = projMethods,
        coordinate_spaces = {
            fgui = "FGUI 根逻辑坐标（root.width x root.height，与设备像素比无关）",
            client_px = "Windows 客户区物理像素（已启用 Per-Monitor DPI V2 的 MCP 进程可直接精确换算）",
            screen_px = "屏幕物理像素（多显示器原点在主屏左上角）",
        },
    }
end

function actions.ui_snapshot(p, work)
    state.ui_epoch = state.ui_epoch + 1
    local nodes = {}
    local budget = {left = tonumber(p.max_nodes) and (tonumber(p.max_nodes) * 8) or 4000, truncated = false}
    local rw, rh = nil, nil
    for _, r in ipairs(fguiRoots(p.root or "all")) do
        if not rw then rw, rh = rootWH(r) end
        walkFGUIRoot(r, {max_depth = tonumber(p.max_depth) or 6, max_nodes = tonumber(p.max_nodes) or 250, filter = p.filter}, nodes, budget)
    end
    return {
        success = true, epoch = state.ui_epoch, size = {w = rw, h = rh}, count = #nodes,
        truncated = budget.truncated, nodes = nodes,
    }
end

local function findNodesMatching(p)
    local matches = {}
    local maxMatches = tonumber(p.limit) or 200
    local budget = {left = tonumber(p.max_nodes) or 20000, truncated = false}
    local tmp = {}
    for _, r in ipairs(fguiRoots(p.root or "all")) do
        walkFGUIRoot(r, {max_depth = tonumber(p.depth) or 16, max_nodes = math.max(20000, maxMatches * 100), filter = "all"}, tmp, budget)
    end
    local function plainHas(s, needle)
        return type(s) == "string" and string.find(s, needle, 1, true) ~= nil
    end
    for _, info in ipairs(tmp) do
        local ok = true
        if p.name and p.name ~= "" and not plainHas(info.name, tostring(p.name)) then ok = false end
        if ok and p.text and p.text ~= "" and not plainHas(info.text, tostring(p.text)) then ok = false end
        if ok and p.cls and p.cls ~= "" and not plainHas(info.cls, tostring(p.cls)) then ok = false end
        if ok and p.path and p.path ~= "" and info.path ~= tostring(p.path) then ok = false end
        if ok and info.visible == false and p.include_hidden ~= true then ok = false end
        if ok then
            table.insert(matches, info)
            if #matches >= maxMatches then break end
        end
    end
    return matches
end

function actions.ui_find(p, work)
    local matches = findNodesMatching(p or {})
    return {success = true, count = #matches, matches = matches}
end

function actions.ui_hit(p, work)
    local x, y = tonumber(p.x), tonumber(p.y)
    if not x or not y then return {success = false, error_code = "INVALID_PARAMS", error = "x,y (fgui logical coords) required"} end
    local roots = fguiRoots(p.root or "GRoot")
    for _, r in ipairs(roots) do
        local ok, obj = callMethod(r.obj, "getObjByPos", {x = x, y = y})
        if (not ok or obj == nil) then
            ok, obj = callMethod(r.obj, "getObjByPos", x, y)
        end
        if ok and obj ~= nil then
            -- 从命中节点沿父链反推真实索引路径（不伪造路径，保证后续 ui_act 精确寻址）
            local chain, cur = {}, obj
            while cur ~= nil and tostring(cur) ~= tostring(r.obj) and #chain < 64 do
                local okP, parent = callMethod(cur, "getParent")
                parent = (okP and parent) or safeIndex(cur, "parent")
                if parent == nil then break end
                local cnt, mode = childCount(parent)
                local foundIdx = nil
                for ci = 0, cnt - 1 do
                    local c = childAt(parent, ci, mode)
                    if c ~= nil and tostring(c) == tostring(cur) then foundIdx = ci; break end
                end
                if foundIdx == nil then break end
                table.insert(chain, 1, foundIdx)
                cur = parent
            end
            local path = r.name
            for _, idx in ipairs(chain) do path = path .. "/" .. tostring(idx) end
            state.ui_epoch = state.ui_epoch + 1
            local info = buildNodeInfo(obj, r.name, {}, 0, false)
            info.path = path
            state.ui_uid_meta[info.ref] = {path = path, name = info.name, kind = "fgui_node"}
            return {success = true, target = info, root = r.name}
        end
    end
    return {success = false, error_code = "NOT_FOUND", error = "no FGUI node hit at logical (" .. tostring(x) .. "," .. tostring(y) .. ")"}
end

function actions.ui_act(p, work)
    local target = p.target
    if p.ref or p.path then target = {ref = p.ref, path = p.path} end
    local op = tostring(p.op or "click")
    if op == "back" then
        local mm = safeIndex(_G, "MiniUIManager")
        local ok = callMethod(mm, "OnAccelKey_Escape") or callMethod(mm, "OnAccelKey_Escape", 27)
        return {success = ok == true or ok ~= false, op = "back", note = "escape dispatched via MiniUIManager"}
    end
    local node, errCode, errMsg = resolveUINode(target)
    if not node then return {success = false, error_code = errCode, error = errMsg} end

    local labelText = nodeText(node) .. " " .. nodeName(node)
    local needGuard, hitWord = needsConfirmForText(labelText)
    if (op == "invoke") then
        local m = string.lower(tostring(p.method or ""))
        for _, gm in ipairs(GUARD_METHODS) do
            if string.find(m, gm, 1, true) then needGuard = true; hitWord = gm end
        end
    end
    if needGuard and p.confirm ~= true then
        return {success = false, error_code = "CONFIRM_REQUIRED", error = "操作涉及敏感词/危险方法 '" .. tostring(hitWord) .. "'，确认后请传 confirm=true 重新调用", node_text = labelText}
    end

    if op == "click" then
        local roots = fguiRoots(target and target.path and string.match(tostring(target.path), "^[^/]+") or "all")
        for _, r in ipairs(roots) do
            local okP, proc = callMethod(r.obj, "getInputProcessor")
            if okP and proc ~= nil and type(safeIndex(proc, "simulateClick")) == "function" then
                local okC, ret = callMethod(proc, "simulateClick", node)
                if okC then
                    return {success = true, op = "click", method = "InputProcessor:simulateClick", inside_lua = true, bypass_uipi = true}
                end
            end
        end
        local okT, retT = callMethod(node, "fireClick")
        if okT then return {success = true, op = "click", method = "node:fireClick"} end
        local okE, retE = callMethod(node, "dispatchEvent", "onClick")
        return {success = okE, op = "click", method = "dispatchEvent(onClick) fallback"}
    elseif op == "set" then
        local text = tostring(p.text or "")
        local any = false
        if callMethod(node, "setText", text) then any = true end
        if callMethod(node, "setTitle", text) then any = true end
        local okI, fuiIn = callMethod(node, "getFuiInput")
        if okI and fuiIn ~= nil then
            if callMethod(fuiIn, "setText", text) then any = true end
        end
        local uiEv = safeIndex(_G, "UIEventType")
        local evType = safeIndex(uiEv, "TextChange")
        local dOk = false
        if evType ~= nil then
            dOk = callMethod(node, "dispatchEvent", evType)
            if not dOk then callMethod(node, "dispatchEvent", evType, text) end
        end
        if p.notify == true or any then
            -- 触发文本变化与失焦通知（若引擎支持）
            pcall(function()
                local dispatcher = safeIndex(node, "dispatcher") or safeIndex(node, "eventDispatcher")
                if dispatcher ~= nil and evType ~= nil then callMethod(dispatcher, "dispatch", evType, text) end
            end)
        end
        local _, nowText = callMethod(node, "getText")
        return {success = any, op = "set", text_applied = nowText or text, dispatched_text_change = dOk and true or false}
    elseif op == "focus" then
        local okF = callMethod(node, "setFocus", true)
        if not okF then okF = callMethod(node, "setFocus") end
        return {success = okF == true or okF ~= false, op = "focus"}
    elseif op == "invoke" then
        local m = tostring(p.method or "")
        local okI, ret = callMethod(node, m, p.text)
        return {success = okI, op = "invoke", method = m, ret = toSafe(ret, 2, {})}
    elseif op == "emit" then
        local ev = p.event or ""
        local okD = callMethod(node, "dispatchEvent", ev, p.data)
        if not okD then okD = callMethod(node, "dispatchEvent", ev) end
        return {success = okD and true or false, op = "emit", event = ev}
    end
    return {success = false, error_code = "INVALID_PARAMS", error = "unknown ui_act op: " .. op}
end

function actions.ui_coord_convert(p, work)
    local roots = fguiRoots("all")
    local r0 = roots[1]
    local gw, gh = r0 and rootWH(r0) or nil, nil
    if r0 then gw, gh = rootWH(r0) end
    local cw = tonumber(p.client_w) or gw or 0
    local ch = tonumber(p.client_h) or gh or 0
    local ox = tonumber(p.client_origin_x) or 0
    local oy = tonumber(p.client_origin_y) or 0
    local sx, sy = tonumber(p.x), tonumber(p.y)
    if not sx or not sy then return {success = false, error = "x,y required"} end
    local space = tostring(p.space or "fgui")
    local fx, fy
    if space == "fgui" then fx, fy = sx, sy
    elseif space == "client_px" then fx, fy = sx / math.max(cw, 1) * (gw or cw), sy / math.max(ch, 1) * (gh or ch)
    elseif space == "screen_px" then fx, fy = (sx - ox) / math.max(cw, 1) * (gw or cw), (sy - oy) / math.max(ch, 1) * (gh or ch)
    else return {success = false, error = "space must be fgui | client_px | screen_px"} end

    local cx_px = fx * cw / math.max(gw or cw, 1)
    local cy_px = fy * ch / math.max(gh or ch, 1)
    return {
        success = true,
        input_space = space,
        fgui = {x = fx, y = fy},
        client_px = {x = cx_px, y = cy_px},
        screen_px = {x = ox + cx_px, y = oy + cy_px},
        fgui_root_size = {w = gw, h = gh},
        client_size = {w = cw, h = ch},
        client_origin_screen_px = {x = ox, y = oy},
    }
end

local function getCameraObject()
    local cam = safeIndex(_G, "Camera")
    if cam ~= nil then return cam end
    local caps = safeIndex(_G, "CameraManager")
    if caps ~= nil then
        local ok, c = callMethod(caps, "GetCamera")
        if ok and c ~= nil then return c end
    end
    return nil
end

function actions.world_to_screen(p, work)
    local cam = getCameraObject()
    local tries = {}
    local x, y, z = tonumber(p.x), tonumber(p.y), tonumber(p.z)
    if not x and p.target ~= nil then
        local id = resolveObjId(p.target)
        local ok, pos = pcall(function() return Actor:GetPosition(id) end)
        if ok and pos then x, y, z = pt3XYZ(pos) end
    end
    if not x then return {success = false, error = "provide x,y,z or target"} end
    z = z or 0
    if cam ~= nil then
        for _, m in ipairs({"WorldToUIPoint", "WorldToViewportPoint"}) do
            local ok, r1, r2 = callMethod(cam, m, x, y, z)
            table.insert(tries, {method = m .. "(x,y,z)", ok = ok, r1 = toSafe(r1, 3, {}), r2 = toSafe(r2, 3, {})})
            if ok and r1 ~= nil then
                return {success = true, method = "Camera:" .. m .. "(x,y,z)", result = toSafe(r1, 4, {}), extra = toSafe(r2, 3, {}), note = "WorldToUIPoint 返回 FGUI/UI 逻辑坐标，可再用 ui_coord_convert 转客户区像素"}
            end
            local ok2, r3, r4 = callMethod(cam, m, {x = x, y = y, z = z})
            table.insert(tries, {method = m .. "(vec)", ok = ok2, r3 = toSafe(r3, 3, {}), r4 = toSafe(r4, 3, {})})
            if ok2 and r3 ~= nil then
                return {success = true, method = "Camera:" .. m .. "(vec)", result = toSafe(r3, 4, {})}
            end
        end
    end
    -- 兜底：Actor:GetScreenPosition（部分客户端实体对象自带）
    if p.target ~= nil then
        local objOk, obj = pcall(function() return GameObject:FindObject(resolveObjId(p.target)) end)
        if objOk and obj ~= nil then
            local okS, sp = callMethod(obj, "GetScreenPosition")
            if okS and sp ~= nil then return {success = true, method = "Actor:GetScreenPosition", result = toSafe(sp, 4, {}), tries = tries} end
        end
    end
    return {success = false, error = "no working camera projection binding in this runtime", camera_found = cam ~= nil, tries = tries}
end

-- 计算相对参考点/玩家朝向的世界坐标偏移：yaw 为度，绕 Y 轴旋转水平 (dx, dz)，高度 dy 不变
local function rotateYawXZ(dx, dz, yawDeg)
    local rad = (tonumber(yawDeg) or 0) * math.pi / 180
    local c, s = math.cos(rad), math.sin(rad)
    return dx * c - dz * s, dx * s + dz * c
end

local function getActorYawDeg(id)
    local names = {"GetFaceYaw", "GetYaw", "GetBodyYaw"}
    for _, m in ipairs(names) do
        if type(safeIndex(Actor, m)) == "function" then
            local ok, v = pcall(function() return Actor[m](Actor, id) end)
            if ok and type(v) == "number" then return v, "Actor:" .. m end
        end
    end
    local ok, dir = pcall(function() return Actor:GetDirection(id) end)
    if ok and dir ~= nil then
        local dx, _, dz = pt3XYZ(dir)
        if dx then return math.deg(math.atan2(dx, dz)), "Actor:GetDirection(atan2)" end
    end
    return 0, "default(0deg)"
end

function actions.world_coords(p, work)
    local op = tostring(p.op or "convert")
    if op == "convert" then
        local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
        local space = tostring(p.space or "world") -- world(连续浮点) 或 block(整数格)
        if space == "block" then
            return {
                success = true, input_space = "block", world = {x = x + 0.5, y = y + 0.5, z = z + 0.5},
                block = {x = math.floor(x), y = math.floor(y), z = math.floor(z)}, rule = "block->world center = (bx+0.5, by+0.5, bz+0.5)",
            }
        end
        local bx, by, bz = math.floor(x), math.floor(y), math.floor(z)
        return {success = true, input_space = "world", world = {x = x, y = y, z = z}, block = {x = bx, y = by, z = bz}, rule = "world->block = (floor(x), floor(y), floor(z))"}
    elseif op == "relative" then
        -- 以参考对象脚底为原点，forward=正前方距离, right=右方距离, up=向上高度偏移（单位：格/米）
        local id = resolveObjId(p.target or "host_player")
        local ok, pos = pcall(function() return Actor:GetPosition(id) end)
        if not ok or pos == nil then ok, pos = pcall(function() return Player:GetPosition(id) end) end
        if not ok or pos == nil then return {success = false, error = "cannot read reference target position"} end
        local ox, oy, oz = pt3XYZ(pos)
        local forward, right, up = tonumber(p.forward) or 0, tonumber(p.right) or 0, tonumber(p.up) or 0
        local yaw, yawSource = getActorYawDeg(id)
        if p.yaw_deg ~= nil then yaw = tonumber(p.yaw_deg) or 0; yawSource = "explicit yaw_deg" end
        -- 约定 yaw=0 朝 +Z，90 朝 -X（顺时针绕 Y 轴）；右向量 = (forwardZ, -forwardX)
        local fx, fz = math.sin(math.rad(yaw)), math.cos(math.rad(yaw))
        local rx, rz = fz, -fx
        local wx = ox + fx * forward + rx * right
        local wy = oy + up
        local wz = oz + fz * forward + rz * right
        return {
            success = true, base_world = {x = ox, y = oy, z = oz}, yaw_deg = yaw, yaw_source = yawSource,
            world = {x = wx, y = wy, z = wz}, block = {x = math.floor(wx), y = math.floor(wy), z = math.floor(wz)},
            convention = "forward 正前方, right 右方, up 向上；block 为所在格整数索引，放置方块建议直接用 block.x/y/z",
        }
    end
    return {success = false, error = "unknown world_coords op: " .. op}
end

function actions.axis_marker(p, work)
    local op = tostring(p.op or "place")
    if op == "clear" then
        local group = p.group_id and tostring(p.group_id) or nil
        local cleared = 0
        for gid, list in pairs(state.axis_markers) do
            if group == nil or gid == group then
                for _, m in ipairs(list) do
                    pcall(function() Block:PlaceBlock(0, m.x, m.y, m.z, 0, -1, nil, false) end)
                    cleared = cleared + 1
                end
                state.axis_markers[gid] = nil
            end
        end
        return {success = true, cleared = cleared}
    end
    -- 在指定世界位置（默认宿主玩家位置）放置坐标轴标记：X红 Y绿 Z蓝 原点白
    local x, y, z = tonumber(p.x), tonumber(p.y), tonumber(p.z)
    if not x then
        local id = resolveObjId(p.target or "host_player")
        local ok, pos = pcall(function() return Actor:GetPosition(id) end)
        if ok and pos then x, y, z = pt3XYZ(pos) end
    end
    x, y, z = x or 0, y or 0, z or 0
    local bx, by, bz = math.floor(x), math.floor(y), math.floor(z)
    local len = tonumber(p.length) or 3
    local bid = tonumber(p.blockid) or 605
    local groupId = tostring(p.group_id or ("m" .. tostring(state.tick_count) .. "_" .. tostring(math.floor(os.clock() * 1000) % 100000)))
    local pts = {{x = bx, y = by, z = bz, c = 0xFFFFFF, label = "origin"}}
    for i = 1, len do
        table.insert(pts, {x = bx + i, y = by, z = bz, c = 0xFF2222, label = "+X" .. tostring(i)})
        table.insert(pts, {x = bx, y = by + i, z = bz, c = 0x22FF22, label = "+Y" .. tostring(i)})
        table.insert(pts, {x = bx, y = by, z = bz + i, c = 0x2266FF, label = "+Z" .. tostring(i)})
    end
    state.axis_markers[groupId] = {}
    local placed = 0
    for _, m in ipairs(pts) do
        local ok = pcall(function() return Block:PlaceBlock(bid, m.x, m.y, m.z, 0, m.c, nil, false) end)
        if ok then
            table.insert(state.axis_markers[groupId], {x = m.x, y = m.y, z = m.z})
            placed = placed + 1
        end
    end
    return {success = placed > 0, group_id = groupId, placed = placed, base_block = {x = bx, y = by, z = bz}, legend = "白=原点 红=+X 绿=+Y(高) 蓝=+Z；清除传 op='clear', group_id=..."}
end

-- 引擎内截图与编号框 overlay（配合 Python 侧等待文件落盘后回传 MCP Image）
function actions.ui_overlay(p, work)
    local op = tostring(p.op or "show")
    if op == "clear" then
        local n = 0
        for _, item in ipairs(state.overlay_nodes) do
            pcall(function()
                if item.node then callMethod(item.node, "removeFromParent") end
                if item.label then callMethod(item.label, "removeFromParent") end
            end)
            n = n + 1
        end
        state.overlay_nodes = {}
        return {success = true, cleared = n}
    end

    local ggraphCls = safeIndex(_G, "GGraph") or safeIndex(_G, "miniui_GGraph")
    local targets = type(p.targets) == "table" and p.targets or {}
    if #targets == 0 and (p.text or p.name) then
        targets = findNodesMatching({text = p.text, name = p.name, limit = tonumber(p.limit) or 20})
    end
    local drawn = {}
    for idx, t in ipairs(targets) do
        local rect = t.rect
        if not rect and (t.ref or t.path) then
            local node = resolveUINode(t)
            if node then rect = nodeGlobalRect(node) end
        end
        if type(rect) == "table" then
            local rx, ry = tonumber(rect.x) or 0, tonumber(rect.y) or 0
            local rw, rh = tonumber(rect.w) or 60, tonumber(rect.h) or 30
            local nodeRef = nil
            if ggraphCls ~= nil then
                local okG, g = callMethod(ggraphCls, "create")
                if okG and g ~= nil then
                    nodeRef = g
                    -- 尝试设置透明底 + 彩色边框（不同版本 drawRect 参数不同，全部 pcall 包裹）
                    pcall(function() if g.drawRect then g:drawRect(rw, rh, 2, 16711680, 0x33000000) end end)
                    pcall(function() if g.SetSize then g:SetSize(rw, rh) end end)
                    callMethod(g, "setSize", rw, rh)
                    callMethod(g, "setPosition", rx, ry)
                    callMethod(g, "setXY", rx, ry)
                    local roots = fguiRoots("GRoot")
                    if #roots == 0 then roots = fguiRoots("all") end
                    if roots[1] then callMethod(roots[1].obj, "addChild", g) end
                    table.insert(state.overlay_nodes, {node = g})
                end
            end
            table.insert(drawn, {index = idx, x = rx, y = ry, w = rw, h = rh, center = {x = rx + rw / 2, y = ry + rh / 2}, drawn = nodeRef ~= nil})
        end
    end
    return {success = true, marked = #drawn, items = drawn, note = "若引擎不支持 GGraph:drawRect 会自动跳过框线绘制但仍返回中心点清单（由 Python 在截图图像上直接绘制编号标注，保证 100% 可见且不污染游戏 UI）"}
end

function actions.ui_shot(p, work)
    local filename = "ui_shot_" .. tostring(os.time()) .. "_" .. tostring(math.floor(os.clock() * 100000) % 1000000) .. ".png"
    local targetPath = joinPath(work.dir, filename)
    local snap = safeIndex(_G, "Snapshot")
    local snapInst = normalizeRootObj(snap)
    if snapInst ~= nil and type(safeIndex(snapInst, "doSnapshotWithCompress")) == "function" then
        local w = tonumber(p.width) or 0
        local h = tonumber(p.height) or 0
        if w == 0 then
            local firstRoot = fguiRoots("all")[1]
            local rw, rh = rootWH(firstRoot or {obj = nil})
            w, h = rw or 1280, rh or 720
        end
        pcall(function() callMethod(snapInst, "setParam", {width = w, height = h, path = targetPath}) end)
        local tries = {
            {targetPath, w, h}, {targetPath, w, h, true}, {targetPath},
        }
        for i, args in ipairs(tries) do
            local a, b, c = args[1], args[2], args[3]
            local ok, ret = callMethod(snapInst, "doSnapshotWithCompress", a, b, c)
            if ok then
                return {success = true, requested = true, path = targetPath, method = "Snapshot:doSnapshotWithCompress(argform_" .. tostring(i) .. ")", ret = toSafe(ret, 2, {})}
            end
        end
        return {success = false, fallback = "win32_client", note = "Snapshot:doSnapshotWithCompress 调用均未命中，Python 可回退 Win32 客户区截图"}
    end
    -- 回退 ccUtils.captureNode（若暴露）
    local cc = safeIndex(_G, "ccUtils")
    if cc ~= nil and type(safeIndex(cc, "captureNode")) == "function" then
        local ok = callMethod(cc, "captureNode", targetPath)
        if ok then return {success = true, requested = true, path = targetPath, method = "ccUtils.captureNode"} end
    end
    return {success = false, fallback = "win32_client", snapshot_global = type(snap) ~= "nil"}
end

-- 桥接客户端内置官方 Lua MCP 工具模块（luascript.ugc.mcp.tools.*），缺失时优雅降级
function actions.official_tool(p, work)
    local modName = tostring(p.module or "")
    if not string.match(modName, "^luascript%.") then
        return {success = false, error_code = "INVALID_PARAMS", error = "module 仅允许 luascript. 开头的模块路径"}
    end
    local req = safeIndex(_G, "require")
    if type(req) ~= "function" then
        return {success = false, error_code = "TOOL_UNAVAILABLE", error = "当前 Lua 沙盒未开放 require"}
    end
    local okM, mod = pcall(req, modName)
    if not okM or type(mod) ~= "table" then
        return {success = false, error_code = "TOOL_UNAVAILABLE", error = "模块不可用: " .. tostring(mod)}
    end
    local toolName = p.tool_name and tostring(p.tool_name) or nil
    local def = nil
    if toolName and type(mod[toolName]) == "table" then
        def = mod[toolName]
    else
        def = mod
    end
    local runner = safeIndex(def, "run")
    if type(runner) ~= "function" then
        -- 有些模块直接导出 { name = { run = fn } }，若传了 tool_name 但没找到，返回可用键列表辅助定位
        local keys = {}
        for k in pairs(mod) do if type(k) == "string" and #keys < 60 then table.insert(keys, k) end end
        table.sort(keys)
        return {success = false, error_code = "NOT_FOUND", error = "未找到可执行的 run 函数，模块顶层键: " .. table.concat(keys, ",")}
    end
    local okR, res = pcall(runner, type(p.args) == "table" and p.args or {})
    if not okR then
        return {success = false, error_code = "EXEC_FAILED", error = tostring(res)}
    end
    return {success = true, module = modName, result = toSafe(res, 6, {})}
end

local handleCommand

local function onTickDir(w)
    for _, wd in ipairs({w}) do
        local idxPath = joinPath(w.dir, INDEX_FILE)
        local idxRaw = w.read(idxPath)
        if idxRaw and idxRaw ~= "" then
            local idx = decodeJson(idxRaw)
            if idx and type(idx.files) == "table" then
                local count = 0
                for _, fname in ipairs(idx.files) do
                    if type(fname) == "string" and string.match(fname, "^cmd_[%w_%-]+%.json$") and not state.processed[fname] and count < 3 then
                        local cmdPath = joinPath(w.dir, fname)
                        local body = w.read(cmdPath)
                        local cmd = decodeJson(body)
                        if cmd and type(cmd.id) ~= "nil" then
                            state.processed[fname] = true
                            count = count + 1
                            local out = nil
                            local nowMs = os.time() * 1000
                            if type(cmd.deadline_ms) == "number" and nowMs > cmd.deadline_ms + 2000 then
                                -- 超过截止时间未被执行的指令直接丢弃，避免游戏卡顿恢复后执行过期操作
                                out = {id = cmd.id, done = true, result = {success = false, error_code = "COMMAND_EXPIRED", error = "指令已过期（超过 deadline_ms），未执行"}}
                            else
                                local ok, result = pcall(function() return handleCommand(cmd, w) end)
                                if ok then
                                    out = {id = cmd.id, done = true, result = toSafe(result, 6, {})}
                                else
                                    out = {id = cmd.id, done = true, result = {success = false, error_code = "EXEC_FAILED", error = tostring(result)}}
                                end
                            end
                            local resName = "res_" .. tostring(cmd.id) .. ".json"
                            pcall(w.write, joinPath(w.dir, resName), encodeJson(out))
                        end
                    end
                end
            end
        end
    end
end

handleCommand = function(cmd, work)
    local act = tostring(cmd.action or "ping")
    local fn = actions[act]
    if not fn then return {error = "unknown action: " .. act} end
    return fn(type(cmd.params) == "table" and cmd.params or {}, work)
end

function Script:OnStart()
    local comp = self
    state.tick_count = 0
    pcall(function() probeIO() end)
    pcall(writeBeacons)
    pcall(function()
        if #state.work_dirs > 0 then
            Chat:SendSystemMsg("[MiniWorld MCP] 桥接已启动 (" .. state.work_dirs[1].backend .. ")")
        else
            Chat:SendSystemMsg("[MiniWorld MCP] 警告：未找到可写文件目录，请检查沙盒权限")
        end
    end)
    self:DoPeriodicTask(function()
        state.tick_count = state.tick_count + 1
        local ok, err = pcall(function()
            runBlockJobs()
            for _, w in ipairs(state.work_dirs) do onTickDir(w) end
        end)
        if not ok then pcall(function() printError("[MW-MCP] " .. tostring(err)) end) end
        if state.tick_count % 10 == 0 then pcall(writeBeacons) end
    end, POLL_INTERVAL, 0)
end

Script.openFnArgs = {}

return Script
