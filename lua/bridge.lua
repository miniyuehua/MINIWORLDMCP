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
                            local ok, result = pcall(function() return handleCommand(cmd, w) end)
                            local out
                            if ok then
                                out = {id = cmd.id, done = true, result = toSafe(result, 5, {})}
                            else
                                out = {id = cmd.id, done = true, result = {error = tostring(result)}}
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
