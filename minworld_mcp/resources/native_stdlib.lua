-- native_stdlib.lua — helper op library for the injected native bridge (dev-mode only).
--
-- Deployed by minworld_mcp.native_ops into an isolated registry-backed Lua session
-- (never into _G), so it does not leak into map save data and survives only inside the
-- bridge session. Every op returns a plain Lua table that the bridge serializes to JSON.
-- Uses official UGC framework service modules (package.loaded["luascript.ugc.framework.services.*"])
-- with global fallback, because the engine's main Lua state does not expose sandbox globals like Player/Block/Actor.
--
-- The loader executes this chunk inside the session environment; session `__index` is _G.

__MW = {}
local M = __MW
M.version = "1.4.1"
M.ops = {}
local ops = M.ops

-- Resolve official UGC framework services from package.loaded first (engine main state),
-- falling back to the sandbox global when called in a script environment.
local function ugc_service(name, global_name)
    local pl = package and package.loaded
    if type(pl) == "table" then
        local m = pl["luascript.ugc.framework.services." .. name]
        if type(m) == "table" then return m end
    end
    local g = rawget(_G, global_name or name)
    if type(g) == "table" then return g end
    return nil
end

local function host_uin()
    local P = ugc_service("Player")
    if P then
        local ok, uin = pcall(function() return P:GetHostUin() end)
        if ok and uin ~= nil then return uin end
    end
    return nil
end

local function resolve_obj(target)
    if target == nil or target == "host_player" or target == "host" or target == 0 then
        return host_uin()
    end
    return tonumber(target) or target
end

local function vec3(v)
    if v == nil then return nil end
    local t = type(v)
    if t ~= "table" and t ~= "userdata" then return v end
    local o = {}
    local any = false
    for _, k in ipairs({ "x", "y", "z" }) do
        local ok, val = pcall(function() return v[k] end)
        if ok and val ~= nil then
            o[k] = tonumber(val) or val
            any = true
        end
    end
    if not any then return tostring(v) end
    return o
end

local function get_model_comp(objId)
    local GO = ugc_service("GameObjectService", "GameObject")
    if not GO or not GO.FindObject then return nil, "GameObjectService not available" end
    local ok, obj = pcall(function() return GO:FindObject(objId) end)
    if not ok or not obj then return nil, "FindObject failed for " .. tostring(objId) end
    local ok2, mc = pcall(function() return obj:GetComponent("Model") end)
    if not ok2 or not mc then return nil, "Model component missing for " .. tostring(objId) end
    return mc, nil
end

-- ---------------------------------------------------------------------------
-- diagnostics
-- ---------------------------------------------------------------------------
function ops.ping(p)
    return { pong = true, version = M.version, via = "native_bridge", host_uin = host_uin() }
end

function ops.probe(p)
    local watch = {
        "io", "getStdioRoot", "SaveToFile", "ReadFromFile", "dofile", "loadstring", "load",
        "loadpackage", "callLuaString", "Mod", "Item", "Actor", "Model", "GameObject", "Player",
        "Block", "World", "Chat", "CustomModelMgr", "ImportCustomModelMgr", "importResModelZip",
        "json", "NetService", "ObjType",
    }
    local found = {}
    for _, k in ipairs(watch) do
        local ok, v = pcall(function() return _G[k] end)
        found[k] = ok and type(v) or "error"
    end
    local okUin, uin = pcall(function() return Player:GetHostUin() end)
    return {
        backend = "native_bridge",
        version = M.version,
        globals_types = found,
        services = (function()
            local st = {}
            for _, n in ipairs({ "Block", "Player", "Actor", "Chat", "Item", "Mod", "GameObjectService" }) do
                st[n] = ugc_service(n, n ~= "GameObjectService" and n or "GameObject") ~= nil
            end
            st.groot = type(rawget(_G, "GRoot")) == "table"
            return st
        end)(),
        host_uin = (function() local u = host_uin(); return u end)() or (okUin and uin or nil),
    }
end

function ops.probe_import_bindings(p)
    local names = {
        "importResModelZip", "ImportModel2Client", "ImportCustomModel", "ImportModelUploadHelper",
        "LoadModelFromFile", "LoadObjModel", "LoadFbxModel", "importResModel",
    }
    local found = {}
    for _, n in ipairs(names) do
        local ok, v = pcall(function() return _G[n] end)
        found[n] = ok and type(v) or "error"
    end
    return { backend = "native_bridge", found = found }
end

-- ---------------------------------------------------------------------------
-- player / world
-- ---------------------------------------------------------------------------
local function pos_xyz(r1, r2, r3)
    if type(r1) == "number" then return r1, tonumber(r2), tonumber(r3) end
    if type(r1) == "table" or type(r1) == "userdata" then
        local okx, x = pcall(function() return r1.x end)
        local oky, y = pcall(function() return r1.y end)
        local okz, z = pcall(function() return r1.z end)
        if okx and x ~= nil then return tonumber(x) or x, tonumber(y), tonumber(z) end
    end
    return nil, nil, nil
end

local function read_pos(id)
    local A = ugc_service("Actor")
    if A then
        local ok, x, y, z = pcall(function() return A:GetPosition(id) end)
        if ok then
            local px, py, pz = pos_xyz(x, y, z)
            if px ~= nil then return px, py, pz end
        end
    end
    local P = ugc_service("Player")
    if P and P.GetPosition then
        local ok, x, y, z = pcall(function() return P:GetPosition(id) end)
        if ok then
            local px, py, pz = pos_xyz(x, y, z)
            if px ~= nil then return px, py, pz end
        end
    end
    return nil
end

function ops.player_pos(p)
    local id = resolve_obj(p.target)
    local x, y, z = read_pos(id)
    if x ~= nil then return { success = true, target = id, pos = { x = x, y = y, z = z } } end
    return { success = false, target = id, error = "position query failed (UGC Actor service)" }
end

function ops.teleport(p)
    local id = resolve_obj(p.target)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local tries = {}
    local A = ugc_service("Actor")
    local P = ugc_service("Player")
    if A then
        table.insert(tries, { "Actor:SetPosition(x,y,z)", function() return A:SetPosition(id, x, y, z) end })
        table.insert(tries, { "Actor:SetPosition(vec)", function() return A:SetPosition(id, { x = x, y = y, z = z }) end })
    end
    if P and P.SetPosition then
        table.insert(tries, { "Player:SetPosition(x,y,z)", function() return P:SetPosition(id, x, y, z) end })
    end
    local log = {}
    for _, t in ipairs(tries) do
        local ok, ret = pcall(t[2])
        table.insert(log, { t[1], ok = ok, accepted = ok and ret ~= false })
        if ok and ret ~= false then
            return { success = true, method = t[1], target = id, x = x, y = y, z = z }
        end
    end
    return { success = false, target = id, attempts = log }
end

function ops.notify(p)
    local msg = tostring(p.msg or "Hello from MiniWorld MCP")
    local C = ugc_service("Chat")
    if C then
        local ok, ret = pcall(function() return C:SendSystemMsg(msg) end)
        if ok then return { success = ret ~= false, msg = msg, via = "Chat:SendSystemMsg" } end
    end
    return { success = false, msg = msg, error = "Chat service SendSystemMsg unavailable" }
end

-- ---------------------------------------------------------------------------
-- blocks (Official UGC3.0 framework service; block coordinates are integers:
--   x = east(+)/west(-), y = up(+), z = south(+)/north(-); FaceDir: 0 west, 1 east,
--   2 south, 3 north, 4 down, 5 up; color = 0xRRGGBB for color blocks, -1 = default)
-- The engine Lua state exposes the UGC framework modules through package.loaded;
-- the global `Block` table only exists inside the sandbox script environment.
-- ---------------------------------------------------------------------------
local function block_service()
    local m = ugc_service("Block")
    if m and type(m.PlaceBlock) == "function" then return m end
    return nil
end

local function block_xyz(b)
    return math.floor(tonumber(b.x) or 0), math.floor(tonumber(b.y) or 0), math.floor(tonumber(b.z) or 0)
end

local function block_id(v)
    local n = tonumber(v)
    if n then return n end
    return v
end

function ops.block_get(p)
    local svc = block_service()
    if not svc then return { success = false, error = "UGC Block service not found (luascript.ugc.framework.services.Block)" } end
    local x, y, z = block_xyz(p)
    local ok, id = pcall(function() return svc:GetBlockID(x, y, z) end)
    if not ok then return { success = false, error = tostring(id) } end
    local out = { success = true, x = x, y = y, z = z, blockid = id }
    local okd, dir = pcall(function() return svc:GetBlockDir(x, y, z) end)
    if okd and dir ~= nil then out.dir = dir end
    local okdata, data = pcall(function() return svc:GetBlockData(x, y, z) end)
    if okdata and data ~= nil then out.data = data end
    return out
end

local function block_apply(blocks, defs, mode, do_verify, world_id, drop)
    local svc = block_service()
    if not svc then return { success = false, error = "UGC Block service not found (luascript.ugc.framework.services.Block)" } end
    if type(blocks) ~= "table" then return { success = false, error = "blocks must be a list" } end
    local done, failed, verified, mismatch, recolored = 0, 0, 0, 0, 0
    local first_error, mismatches = nil, {}
    for _, b in ipairs(blocks) do
        local x, y, z = block_xyz(b)
        local want = block_id(b.blockid or defs.blockid or 605)
        local face = b.face or defs.face or 0
        local color = b.color
        if color == nil then color = defs.color end
        if color == nil then color = -1 end
        -- Colored placement (color block 605 + 0xRRGGBB) is quantized by the engine to a
        -- pre-dyed block id (red -> 610, black -> 602, yellow -> 613, ...), so a read-back id
        -- will not equal the requested id. For tinted writes we accept any non-air block that
        -- differs from what was in the cell before.
        local tinted = mode ~= "remove" and color ~= -1
        local before
        if do_verify and tinted then
            local bok, bid = pcall(function() return svc:GetBlockID(x, y, z) end)
            if bok then before = bid end
        end
        local ok, ret
        if mode == "remove" then
            ok, ret = pcall(function()
                if world_id ~= nil then return svc:DestroyBlock(x, y, z, drop, world_id, false) end
                return svc:DestroyBlock(x, y, z, drop)
            end)
        elseif mode == "replace" then
            ok, ret = pcall(function()
                if world_id ~= nil then return svc:ReplaceBlock(want, x, y, z, face, color, world_id, false) end
                return svc:ReplaceBlock(want, x, y, z, face, color)
            end)
        else
            ok, ret = pcall(function()
                if world_id ~= nil then return svc:PlaceBlock(want, x, y, z, face, color, world_id, false) end
                return svc:PlaceBlock(want, x, y, z, face, color)
            end)
        end
        if ok and ret ~= false then
            done = done + 1
            if do_verify then
                local vok, cur = pcall(function() return svc:GetBlockID(x, y, z) end)
                local expect = mode == "remove" and 0 or want
                local matched = vok and cur == expect
                if not matched and tinted and vok and cur ~= nil and cur ~= 0 and cur ~= before then
                    matched = true
                    recolored = recolored + 1
                end
                if matched then
                    verified = verified + 1
                else
                    mismatch = mismatch + 1
                    if #mismatches < 8 then
                        table.insert(mismatches, { x = x, y = y, z = z, want = expect, got = vok and cur or nil })
                    end
                end
            end
        else
            failed = failed + 1
            if not first_error then
                local label = mode == "remove" and "DestroyBlock" or (mode == "replace" and "ReplaceBlock" or "PlaceBlock")
                first_error = ok and (label .. " returned false") or tostring(ret)
            end
        end
    end
    local out = {
        success = failed == 0 and mismatch == 0,
        done = done, failed = failed, verified = verified, mismatch = mismatch,
        recolored = recolored, first_error = first_error,
    }
    if #mismatches > 0 then out.mismatches = mismatches end
    return out
end

function ops.place_batch(p)
    return block_apply(p.blocks, { blockid = p.blockid or 605, face = p.face or 0, color = p.color },
        p.mode or "place", p.verify ~= false, p.world_id, false)
end

function ops.block_remove(p)
    return block_apply(p.blocks, {}, "remove", p.verify ~= false, p.world_id, p.drop == true)
end

-- ---------------------------------------------------------------------------
-- model / actor visuals
-- ---------------------------------------------------------------------------
function ops.set_model(p)
    local id = resolve_obj(p.target)
    local list = {}
    if type(p.candidates) == "table" then
        for _, m in ipairs(p.candidates) do
            if type(m) == "string" and m ~= "" then table.insert(list, m) end
        end
    end
    if type(p.model) == "string" and p.model ~= "" then table.insert(list, p.model) end
    if #list == 0 then return { success = false, error = "no model or candidates given" } end

    local method = p.method or "auto"
    local enableCustom = p.enable_custom ~= false
    local attempts = {}

    if method == "actor" or method == "auto" then
        for _, m in ipairs(list) do
            local A = ugc_service("Actor")
            if not A or not A.ChangeCustomModel then break end
            local ok, ret = pcall(function() return A:ChangeCustomModel(id, m) end)
            table.insert(attempts, { method = "Actor:ChangeCustomModel", model_str = m, ok = ok, accepted = ok and ret ~= false })
            if ok and ret ~= false then
                return { success = true, method = "Actor:ChangeCustomModel", model_str = m, objid = id, attempts = attempts }
            end
        end
    end

    if method == "component" or method == "auto" then
        for _, m in ipairs(list) do
            local mc, err = get_model_comp(id)
            if mc then
                if enableCustom then pcall(function() mc:SetCustomModel(true) end) end
                local ok = pcall(function() return mc:SetModel(m) end)
                local ok2, cur = pcall(function() return mc:GetModel() end)
                table.insert(attempts, {
                    method = "Model:SetModel", model_str = m, ok = ok, current = ok2 and cur or nil,
                })
                if ok then
                    return {
                        success = true, method = "Model:SetModel", model_str = m, objid = id,
                        current_model = ok2 and cur or nil,
                        note = "SetModel submitted; assets load async, query GetModel() later via mw_native_lua",
                        attempts = attempts,
                    }
                end
            else
                table.insert(attempts, { method = "Model:SetModel", model_str = m, ok = false, err = err })
            end
        end
    end
    return { success = false, attempts = attempts }
end

function ops.attach_model(p)
    local id = resolve_obj(p.target)
    local mc, err = get_model_comp(id)
    if not mc then return { success = false, error = err } end
    local model = tostring(p.model or "")
    if model == "" then return { success = false, error = "model required" } end
    if p.bone_name ~= nil and tostring(p.bone_name) ~= "" then
        local pos = type(p.pos) == "table" and p.pos or { x = 0, y = 0, z = 0 }
        local scale = type(p.scale) == "table" and p.scale or { x = 1, y = 1, z = 1 }
        local rot = type(p.rotate) == "table" and p.rotate or { x = 0, y = 0, z = 0 }
        local partName = p.part_name and tostring(p.part_name) or nil
        local ok, r = pcall(function()
            mc:AddAnchorMeshItemForTrigger(model, tostring(p.bone_name), pos, scale, rot, partName)
            return true
        end)
        return {
            success = ok and r == true, method = "AddAnchorMeshItemForTrigger",
            model_str = model, bone_name = p.bone_name,
        }
    end
    local anchorId = tonumber(p.anchor_id) or 0
    local partType = tonumber(p.part_type) or 0
    local ok, num = pcall(function() return mc:AddAnchorMeshItemWithParam(model, anchorId, partType) end)
    local count = 0
    if ok and type(num) == "number" and num > 0 then count = num end
    return {
        success = count > 0, method = "AddAnchorMeshItemWithParam", count = count,
        model_str = model, anchor_id = anchorId,
    }
end

function ops.remove_model_part(p)
    local id = resolve_obj(p.target)
    local mc, err = get_model_comp(id)
    if not mc then return { success = false, error = err } end
    if p.part_name ~= nil and tostring(p.part_name) ~= "" then
        local ok = pcall(function() mc:RemoveAnchorMeshItemByName(tostring(p.part_name)) end)
        return { success = ok, by = "part_name" }
    elseif p.bone_name ~= nil and tostring(p.bone_name) ~= "" then
        local ok = pcall(function() mc:RemoveAnchorMeshItemByBoneName(tostring(p.bone_name)) end)
        return { success = ok, by = "bone_name" }
    end
    local idx = tonumber(p.index) or 1
    local ok = pcall(function() mc:RemoveAnchorMeshItem(idx) end)
    return { success = ok, by = "index", index = idx }
end

function ops.play_anim(p)
    local id = resolve_obj(p.target)
    local tag = tostring(p.anim or "")
    local speed = tonumber(p.speed) or 1
    local isLoop = p.loop == true
    local mc = get_model_comp(id)
    if mc then
        local ok = pcall(function() mc:PlayAni(tag, speed, isLoop) end)
        if ok then return { success = true, method = "Model:PlayAni", anim = tag } end
    end
    local A = ugc_service("Actor")
    if A and A.PlayAnim then
        local ok2, ret = pcall(function() return A:PlayAnim(id, tag) end)
        return { success = ok2 and ret ~= false, method = "Actor:PlayAnim", anim = tag }
    end
    return { success = false, method = "Actor:PlayAnim", anim = tag, error = "play anim unavailable" }
end

function ops.recover_model(p)
    local id = resolve_obj(p.target)
    local A = ugc_service("Actor")
    if not A or not A.RecoverinitialModel then return { success = false, target = id, error = "Actor service unavailable" } end
    local ok, ret = pcall(function() return A:RecoverinitialModel(id) end)
    return { success = ok and ret ~= false, target = id }
end

function ops.spawn_prefab(p)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local num = tonumber(p.num) or 1
    local trigger = p.trigger == true
    local worldId = p.world_id and tonumber(p.world_id) or nil

    local GO = ugc_service("GameObjectService", "GameObject")
    if not GO then return { success = false, error = "GameObjectService not available" } end
    if type(p.prefab_id) == "string" and not tonumber(p.prefab_id) then
        local out = {}
        for _ = 1, num do
            local ok, obj = pcall(function() return GO:CreatePrefabInst(p.prefab_id, worldId, x, y, z, trigger) end)
            if ok and obj then
                local okId, oid = pcall(function() return obj:GetId() end)
                table.insert(out, okId and oid or tostring(obj))
            end
        end
        return { success = #out > 0, method = "GameObjectService:CreatePrefabInst", objids = out }
    end

    local prefabId = tonumber(p.prefab_id) or p.prefab_id
    local ModSvc = ugc_service("Mod")
    if p.asset_id and ModSvc and type(ModSvc.GetCfgIdByAssetId) == "function" then
        local okA, cfg = pcall(function() return ModSvc:GetCfgIdByAssetId(tostring(p.asset_id)) end)
        if okA and cfg then prefabId = cfg end
    end
    local objType = p.object_type
    if type(objType) == "string" and type(ObjType) == "table" then
        objType = ObjType[objType] or tonumber(objType)
    end
    objType = tonumber(objType) or (type(ObjType) == "table" and ObjType.Mob) or 1

    local ok, objs = pcall(function() return GO:CreatePrefab(objType, prefabId, x, y, z, num, trigger, worldId) end)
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
    return {
        success = ok and #ids > 0, method = "GameObjectService:CreatePrefab",
        object_type = objType, prefab_id = prefabId, objids = ids,
    }
end

function ops.item_add_part(p)
    local instId = tonumber(p.inst_id) or p.inst_id
    local partName = tostring(p.part_name or "part1")
    local boneName = tostring(p.bone_name or "muzzle")
    local modelStr = tostring(p.model or "")
    local offset = type(p.offset) == "table" and p.offset or { x = 0, y = 0, z = 0 }
    local rot = type(p.rot) == "table" and p.rot or { x = 0, y = 0, z = 0 }
    local scale = type(p.scale) == "table" and p.scale or { x = 1, y = 1, z = 1 }
    local It = ugc_service("Item")
    if not It then return { success = false, error = "Item service not available" } end
    local ok1, ret1 = pcall(function()
        return It:AddSubModelPart(instId, partName, boneName, modelStr, offset, rot, scale)
    end)
    if ok1 then
        return { success = ret1 ~= false, method = "Item:AddSubModelPart(vec)", accepted = ret1 ~= false }
    end
    local ok2, ret2 = pcall(function() return It:AddSubModelPart(instId, partName, boneName, modelStr) end)
    return { success = ok2 and ret2 ~= false, method = "Item:AddSubModelPart(basic)", accepted = ok2 and ret2 ~= false }
end

function ops.item_del_part(p)
    local instId = tonumber(p.inst_id) or p.inst_id
    local key = p.part_name or p.index or 1
    local It = ugc_service("Item")
    if not It then return { success = false, error = "Item service not available" } end
    local ok, ret = pcall(function() return It:DeleteSubModelPart(instId, key) end)
    return { success = ok and ret ~= false, accepted = ok and ret ~= false }
end

-- ---------------------------------------------------------------------------
-- local world archives: list maps and enter a map without touching the UI
-- (C++ hosted WorldArchiveMgr; verified: requestEnterWorld goes from lobby to edit mode)
-- ---------------------------------------------------------------------------
local function world_mgr()
    local ok, m = pcall(function() return WorldArchiveMgr end)
    if ok and m ~= nil then return m end
    return nil
end

local function cur_world_id()
    local mgr = world_mgr()
    if not mgr then return nil end
    local ok, v = pcall(function() return mgr:getCurWorldId() end)
    if ok then return v end
    ok, v = pcall(function() return mgr.getCurWorldId(mgr) end)
    if ok then return v end
    return nil
end

local function field_of(obj, names)
    for _, n in ipairs(names) do
        local ok, v = pcall(function() return obj[n] end)
        if ok and v ~= nil and type(v) ~= "function" then return v end
    end
    return nil
end

function ops.list_maps(p)
    local mgr = world_mgr()
    if not mgr then return { success = false, error = "WorldArchiveMgr not available" } end
    local okw, wl = pcall(function() return mgr:getMyWorldList() end)
    if (not okw or wl == nil) then okw, wl = pcall(function() return mgr.getMyWorldList(mgr) end) end
    if not okw or wl == nil then
        return { success = false, error = "getMyWorldList failed: " .. tostring(wl) }
    end
    local okn, n = pcall(function() return wl:getNumWorld() end)
    if (not okn or type(n) ~= "number") then okn, n = pcall(function() return wl.getNumWorld(wl) end) end
    if not okn or type(n) ~= "number" then
        return { success = false, error = "getNumWorld failed: " .. tostring(n) }
    end
    local needle = type(p.filter) == "string" and string.lower(p.filter) or ""
    local maps = {}
    for i = 0, n - 1 do
        local okd, d = pcall(function() return wl:getWorldDesc(i) end)
        if okd and d ~= nil then
            local e = { index = i }
            e.worldid = field_of(d, { "worldid", "worldId", "id" })
            e.name = field_of(d, { "worldname", "worldName", "name" })
            e.worldtype = field_of(d, { "worldtype", "worldType" })
            e.gameLabel = field_of(d, { "gameLabel", "gamelabel" })
            e.owneruin = field_of(d, { "owneruin", "ownerUin" })
            e.realowneruin = field_of(d, { "realowneruin", "realOwnerUin" })
            e.fromowid = field_of(d, { "fromowid", "fromOwid" })
            if e.gameLabel == nil then
                local okl, lv = pcall(function() return wl:getWorldGameLabel(i) end)
                if okl then e.gameLabel = lv end
            end
            local hit = needle == ""
                or (e.name ~= nil and string.find(string.lower(tostring(e.name)), needle, 1, true) ~= nil)
                or (e.worldid ~= nil and string.find(tostring(e.worldid), needle, 1, true) ~= nil)
            if hit then table.insert(maps, e) end
        end
    end
    return { success = true, count = #maps, total = n, cur_world = cur_world_id(), maps = maps }
end

function ops.enter_map(p)
    local mgr = world_mgr()
    if not mgr then return { success = false, error = "WorldArchiveMgr not available" } end
    local wid = p.worldid
    if wid == nil or tostring(wid) == "" then return { success = false, error = "worldid required" } end
    if p.confirm ~= true then return { success = false, error = "confirm required to enter a map" } end
    local before = cur_world_id()
    local ok, ret = pcall(function() return mgr:requestEnterWorld(wid) end)
    if not ok then ok, ret = pcall(function() return mgr.requestEnterWorld(mgr, wid) end) end
    if not ok then
        return { success = false, error = "requestEnterWorld failed: " .. tostring(ret), cur_world = before }
    end
    if ret == false then
        return { success = false, error = "requestEnterWorld returned false", worldid = wid, cur_world = before }
    end
    return {
        success = true, accepted = true, method = "WorldArchiveMgr:requestEnterWorld",
        worldid = wid, cur_world = before, ret = (ret == nil) and true or ret,
    }
end

function ops.game_state(p)
    local function T(f) local ok, r = pcall(f); if ok then return r end; return nil end
    local st = {}
    st.lobby = T(function() return IsMiniLobbyShown() end) and true or false
    st.edit = T(function() return IsUGCEditMode() end) and true or false
    st.editing = T(function() return IsUGCEditing() end) and true or false
    st.running = T(function() return IsUGCRunning() end) and true or false
    st.cur_world = T(function() return WorldArchiveMgr:getCurWorldId() end)
    st.world = type(rawget(_G, "World"))
    st.player = type(rawget(_G, "Player"))
    local g = rawget(_G, "ClientGameMgr")
    if g then
        local lg = T(function() return g:getLoadingGame() end)
        st.loading = (type(lg) == "userdata")
    end
    return { success = true, state = st }
end

-- ---------------------------------------------------------------------------
-- FGUI semantic tree / internal click (runs in the engine main Lua state via GRoot.getInstance)
-- Coordinates: fgui logical space (root getWidth/getHeight), client_px, screen_px.
-- ---------------------------------------------------------------------------
M.ui_uid_seq = M.ui_uid_seq or 0
M.ui_uid_meta = M.ui_uid_meta or {}
M.ui_epoch = M.ui_epoch or 0
M.axis_markers = M.axis_markers or {}

local unpack_ = unpack or table.unpack

local function safeIndex(obj, key)
    if obj == nil then return nil end
    local ok, v = pcall(function() return obj[key] end)
    if ok then return v end
    return nil
end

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

local function toSafe(v, depth, seen)
    local tv = type(v)
    if tv == "string" or tv == "number" or tv == "boolean" or tv == "nil" then return v end
    if tv == "table" then
        if depth <= 0 then return "<table>" end
        seen = seen or {}
        if seen[v] then return "<cycle>" end
        seen[v] = true
        local out, count = {}, 0
        for k, val in pairs(v) do
            count = count + 1
            if count > 80 then out.__truncated = true; break end
            local key = (type(k) == "string" or type(k) == "number") and k or tostring(k)
            out[key] = toSafe(val, depth - 1, seen)
        end
        seen[v] = nil
        return out
    end
    return "<" .. tv .. ">"
end

local function ptXY(p, extraY)
    if type(p) == "number" and type(extraY) == "number" then return p, extraY end
    if p == nil then return nil, nil end
    local x, y = safeIndex(p, "x"), safeIndex(p, "y")
    if x == nil then x = safeIndex(p, "X") end
    if y == nil then y = safeIndex(p, "Y") end
    if type(x) == "number" and type(y) == "number" then return x, y end
    local ok, gx, gy = callMethod(p, "getX")
    local ok2, gy2 = callMethod(p, "getY")
    if ok and ok2 and type(gx) == "number" and type(gy2) == "number" then return gx, gy2 end
    return nil, nil
end

local function normalizeRootObj(g)
    if g == nil then return nil end
    if type(g) == "table" then
        local ok, inst = callMethod(g, "getInstance")
        if ok and (type(inst) == "userdata" or type(inst) == "table") then return inst end
    end
    return g
end

local function fguiRoots(rootSelector)
    local roots, seen, names = {}, {}, {}
    if rootSelector and rootSelector ~= "" and rootSelector ~= "all" then
        local sel = tostring(rootSelector)
        if sel == "root" or sel == "GRoot" or sel == "groot" then names = { "GRoot" } else names = { sel } end
    else
        names = { "GRoot" }
    end
    for _, gn in ipairs(names) do
        local g = rawget(_G, gn)
        local r = normalizeRootObj(g)
        if r ~= nil then
            local key = tostring(r)
            if not seen[key] then
                seen[key] = true
                local label = gn == "GRoot" and "groot" or gn
                table.insert(roots, { name = label, obj = r })
            end
        end
    end
    return roots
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

local function rootWH(r) return nodeWH(r.obj) end

local function childCount(node)
    local ok, n = callMethod(node, "getNumChildren")
    if ok and type(n) == "number" then return n, "method" end
    local okc, n2 = callMethod(node, "getChildCount")
    if okc and type(n2) == "number" then return n2, "method" end
    local nc = safeIndex(node, "numChildren")
    if type(nc) == "number" then return nc, "method" end
    if type(nc) == "function" then
        local okf, v = callMethod(node, "numChildren")
        if okf and type(v) == "number" then return v, "method" end
    end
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
    for _, m in ipairs({ "getText", "getTitle" }) do
        local ok, t = callMethod(node, m)
        if ok and type(t) == "string" and t ~= "" then return t end
    end
    for _, k in ipairs({ "text", "title" }) do
        local v = safeIndex(node, k)
        if type(v) == "string" and v ~= "" then return v end
    end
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
    local short = string.match(s, "([%w_.]+):?%s*0x")
    if short and short ~= "userdata" and short ~= "table" then return short end
    local c = safeIndex(node, "className") or safeIndex(node, "cls")
    if type(c) == "string" and c ~= "" then return c end
    -- Real miniui userdata tostring is "userdata: 0x..." and tolua metatables hide the class
    -- name; infer a stable miniui class label from method signatures instead.
    if type(safeIndex(node, "getFuiInput")) == "function" then return "miniui.GTextInput" end
    if type(safeIndex(node, "getTitle")) == "function" or type(safeIndex(node, "getTextField")) == "function" then
        return "miniui.GButton"
    end
    if type(safeIndex(node, "numChildren")) == "function" or type(safeIndex(node, "getChildAt")) == "function" then
        return "miniui.GComponent"
    end
    if type(safeIndex(node, "getText")) == "function" then return "miniui.GText" end
    return type(node) == "userdata" and "miniui.GObject" or "GObject"
end

local function nodeGlobalRect(node)
    local w, h = nodeWH(node)
    w = w or 0; h = h or 0
    local gx, gy = nil, nil
    local okL, lx, ly = callMethod(node, "localToGlobal", { x = 0, y = 0 })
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
            gx, gy = gx + x, gy + y
            local okP, parent = callMethod(cur, "getParent")
            cur = (okP and parent) or safeIndex(cur, "parent")
            depth = depth + 1
        end
    end
    return { x = gx, y = gy, w = w, h = h, cx = gx + w * 0.5, cy = gy + h * 0.5 }
end

local function nodeVisible(node)
    local ok, v = callMethod(node, "isVisible")
    if ok and type(v) == "boolean" then return v end
    local vis = safeIndex(node, "visible")
    if type(vis) == "boolean" then return vis end
    return true
end

local GUARD_WORDS = { "购买", "充值", "支付", "删除", "发布", "退出", "分享", "解散", "举报", "清空", "销毁", "覆盖" }
local GUARD_METHODS = { "delete", "remove", "destroy", "buy", "pay", "quit", "exit", "clear", "reset", "cover" }

local function needsConfirmForText(text)
    for _, w in ipairs(GUARD_WORDS) do
        if string.find(text or "", w, 1, true) then return true, w end
    end
    return false, nil
end

local function buildNodeInfo(node, rootName, indices, depth, interactiveFilter)
    local rect = nodeGlobalRect(node)
    local name, text, cls, vis = nodeName(node), nodeText(node), nodeClass(node), nodeVisible(node)
    local touchable = safeIndex(node, "touchable")
    if type(touchable) == "function" then touchable = select(2, callMethod(node, "touchable")) end
    local interactive = (touchable == true) or string.find(cls, "Button", 1, true) ~= nil
        or string.find(cls, "TextInput", 1, true) ~= nil or (text ~= "")
    local path = rootName
    for _, idx in ipairs(indices) do path = path .. "/" .. tostring(idx) end
    local include = (not interactiveFilter) or interactive or text ~= ""
    if not include then return nil, false end
    M.ui_uid_seq = M.ui_uid_seq + 1
    local uid = "u" .. tostring(M.ui_uid_seq)
    M.ui_uid_meta[uid] = { path = path, name = name }
    return {
        ref = uid, path = path, name = name, cls = cls, text = text,
        visible = vis, interactive = interactive, depth = depth,
        rect = { x = rect.x, y = rect.y, w = rect.w, h = rect.h },
        center = { x = rect.cx, y = rect.cy },
        root = rootName,
    }, true
end

local function walkFGUIRoot(rootInfo, opts, out, budget)
    local maxDepth = opts.max_depth or 6
    local maxNodes = opts.max_nodes or 250
    local interactiveFilter = opts.filter == "interactive"
    local n = 0
    local function visit(node, indices, depth)
        if n >= budget.left or #out >= maxNodes then budget.truncated = true; return end
        n, budget.left = n + 1, budget.left - 1
        local info, include = buildNodeInfo(node, rootInfo.name, indices, depth, interactiveFilter)
        if include and info then table.insert(out, info) end
        if depth < maxDepth then
            local cnt, mode = childCount(node)
            for i = 0, cnt - 1 do
                if #out >= maxNodes or budget.left <= 0 then budget.truncated = true; break end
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

local function findNodesMatching(p)
    local matches = {}
    local maxMatches = tonumber(p.limit) or 200
    local budget = { left = tonumber(p.max_nodes) or 20000, truncated = false }
    local tmp = {}
    for _, r in ipairs(fguiRoots(p.root or "all")) do
        walkFGUIRoot(r, { max_depth = tonumber(p.depth) or 16, max_nodes = math.max(20000, maxMatches * 100), filter = "all" }, tmp, budget)
    end
    local function plainHas(s, needle) return type(s) == "string" and string.find(s, needle, 1, true) ~= nil end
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

local function resolveUINode(target)
    if target == nil or type(target) ~= "table" then return nil, "INVALID_PARAMS", "target must be {ref?, path?} table" end
    local path, ref = target.path, target.ref
    if path == nil and ref ~= nil and M.ui_uid_meta[tostring(ref)] then path = M.ui_uid_meta[tostring(ref)].path end
    if type(path) ~= "string" or path == "" then return nil, "STALE_REF", "target missing path/ref; call ui_find or ui_snapshot first" end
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
        if idx < 0 or idx >= cnt then return nil, "STALE_REF", "child index out of range" end
        node = childAt(node, idx, mode)
        if node == nil then return nil, "STALE_REF", "child node vanished at " .. path end
    end
    if ref ~= nil and M.ui_uid_meta[tostring(ref)] and M.ui_uid_meta[tostring(ref)].name ~= "" then
        local expected = M.ui_uid_meta[tostring(ref)].name
        local nowName = nodeName(node)
        if nowName ~= expected then
            return nil, "STALE_REF", "node identity changed at " .. path
        end
    end
    return node, nil, nil
end

function ops.ui_probe(p)
    local caps, rootsInfo = {}, {}
    for _, r in ipairs(fguiRoots("all")) do
        local w, h = rootWH(r)
        local procOk, proc = callMethod(r.obj, "getInputProcessor")
        table.insert(rootsInfo, {
            name = r.name, w = w, h = h,
            has_getObjByPos = type(safeIndex(r.obj, "getObjByPos")) == "function",
            simulateClick = procOk and proc ~= nil and type(safeIndex(proc, "simulateClick")) == "function" or false,
        })
    end
    caps.fgui_roots = #rootsInfo
    caps.snapshot_global = type(rawget(_G, "Snapshot")) ~= "nil"
    caps.require = type(rawget(_G, "require")) == "function"
    return {
        success = true, roots = rootsInfo, caps = caps,
        coordinate_spaces = {
            fgui = "FGUI 根逻辑坐标（root w x h，与 DPI/分辨率无关）",
            client_px = "Windows 客户区物理像素",
            screen_px = "Windows 屏幕物理像素",
        },
    }
end

function ops.ui_snapshot(p)
    M.ui_epoch = M.ui_epoch + 1
    local nodes = {}
    local maxNodes = tonumber(p.max_nodes) or 250
    local budget = { left = math.min(maxNodes * 8, 20000), truncated = false }
    local rw, rh = nil, nil
    for _, r in ipairs(fguiRoots(p.root or "all")) do
        if not rw then rw, rh = rootWH(r) end
        walkFGUIRoot(r, { max_depth = tonumber(p.max_depth) or 6, max_nodes = maxNodes, filter = p.filter }, nodes, budget)
    end
    return {
        success = true, epoch = M.ui_epoch, size = { w = rw, h = rh }, count = #nodes,
        truncated = budget.truncated or (#nodes >= maxNodes), nodes = nodes,
    }
end

function ops.ui_find(p)
    local matches = findNodesMatching(p or {})
    return { success = true, count = #matches, matches = matches }
end

function ops.ui_hit(p)
    local x, y = tonumber(p.x), tonumber(p.y)
    if not x or not y then return { success = false, error_code = "INVALID_PARAMS", error = "x,y (fgui logical coords) required" } end
    for _, r in ipairs(fguiRoots(p.root or "GRoot")) do
        local ok, obj = callMethod(r.obj, "getObjByPos", { x = x, y = y })
        if (not ok or obj == nil) then ok, obj = callMethod(r.obj, "getObjByPos", x, y) end
        if ok and obj ~= nil then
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
            local info = buildNodeInfo(obj, r.name, {}, 0, false)
            if info then
                info.path = path
                M.ui_uid_meta[info.ref] = { path = path, name = info.name }
                return { success = true, target = info, root = r.name }
            end
        end
    end
    return { success = false, error_code = "NOT_FOUND", error = "no FGUI node hit at logical (" .. tostring(x) .. "," .. tostring(y) .. ")" }
end

function ops.ui_act(p)
    local target = p.target
    if p.ref or p.path then target = { ref = p.ref, path = p.path } end
    local op = tostring(p.op or "click")
    if op == "back" then
        local mm = rawget(_G, "MiniUIManager")
        local ok = callMethod(mm, "OnAccelKey_Escape") or callMethod(mm, "OnAccelKey_Escape", 27)
        return { success = ok == true, op = "back" }
    end
    local node, errCode, errMsg = resolveUINode(target)
    if not node then return { success = false, error_code = errCode, error = errMsg } end
    local labelText = nodeText(node) .. " " .. nodeName(node)
    local needGuard, hitWord = needsConfirmForText(labelText)
    if op == "invoke" then
        local m = string.lower(tostring(p.method or ""))
        for _, gm in ipairs(GUARD_METHODS) do
            if string.find(m, gm, 1, true) then needGuard, hitWord = true, gm end
        end
    end
    if needGuard and p.confirm ~= true then
        return { success = false, error_code = "CONFIRM_REQUIRED", error = "操作涉及敏感词/危险方法 '" .. tostring(hitWord) .. "'，需 confirm=true" }
    end
    if op == "click" then
        local roots = fguiRoots("GRoot")
        for _, r in ipairs(roots) do
            local okP, proc = callMethod(r.obj, "getInputProcessor")
            if okP and proc ~= nil and type(safeIndex(proc, "simulateClick")) == "function" then
                local okC = callMethod(proc, "simulateClick", node)
                if okC then return { success = true, op = "click", method = "InputProcessor:simulateClick", inside_lua = true, bypass_uipi = true } end
            end
        end
        local okT = callMethod(node, "fireClick")
        if okT then return { success = true, op = "click", method = "node:fireClick" } end
        local okE = callMethod(node, "dispatchEvent", "onClick")
        if not okE then okE = callMethod(node, "dispatchEvent", "onClick", { target = node }) end
        return { success = okE and true or false, op = "click", method = "dispatchEvent(onClick)" }
    elseif op == "set" then
        local text, any = tostring(p.text or ""), false
        if callMethod(node, "setText", text) then any = true end
        if callMethod(node, "setTitle", text) then any = true end
        local okI, fuiIn = callMethod(node, "getFuiInput")
        if okI and fuiIn ~= nil then if callMethod(fuiIn, "setText", text) then any = true end end
        local _, nowText = callMethod(node, "getText")
        return { success = any, op = "set", text_applied = nowText or text }
    elseif op == "focus" then
        local okF = callMethod(node, "setFocus", true)
        return { success = okF and true or false, op = "focus" }
    elseif op == "invoke" then
        local m = tostring(p.method or "")
        local okI, ret = callMethod(node, m, p.text)
        return { success = okI, op = "invoke", method = m, ret = toSafe(ret, 2, {}) }
    elseif op == "emit" then
        local okD = callMethod(node, "dispatchEvent", p.event or "", p.data)
        return { success = okD and true or false, op = "emit" }
    end
    return { success = false, error_code = "INVALID_PARAMS", error = "unknown ui_act op: " .. op }
end

function ops.ui_coord_convert(p)
    local r0 = fguiRoots("all")[1]
    local gw, gh
    if r0 then gw, gh = rootWH(r0) end
    local cw = tonumber(p.client_w) or gw or 0
    local ch = tonumber(p.client_h) or gh or 0
    local ox = tonumber(p.client_origin_x) or 0
    local oy = tonumber(p.client_origin_y) or 0
    local sx, sy = tonumber(p.x), tonumber(p.y)
    if not sx or not sy then return { success = false, error = "x,y required" } end
    local space = tostring(p.space or "fgui")
    local fx, fy
    if space == "fgui" then fx, fy = sx, sy
    elseif space == "client_px" then fx, fy = sx / math.max(cw, 1) * (gw or cw), sy / math.max(ch, 1) * (gh or ch)
    elseif space == "screen_px" then fx, fy = (sx - ox) / math.max(cw, 1) * (gw or cw), (sy - oy) / math.max(ch, 1) * (gh or ch)
    else return { success = false, error = "space must be fgui | client_px | screen_px" } end
    local cx_px = fx * cw / math.max(gw or cw, 1)
    local cy_px = fy * ch / math.max(gh or ch, 1)
    return {
        success = true, input_space = space,
        fgui = { x = fx, y = fy }, client_px = { x = cx_px, y = cy_px }, screen_px = { x = ox + cx_px, y = oy + cy_px },
        fgui_root_size = { w = gw, h = gh }, client_size = { w = cw, h = ch },
        client_origin_screen_px = { x = ox, y = oy },
    }
end

local function rotateYawXZ(dx, dz, yawDeg)
    local rad = (tonumber(yawDeg) or 0) * math.pi / 180
    local c, s = math.cos(rad), math.sin(rad)
    return dx * c - dz * s, dx * s + dz * c
end

function ops.world_coords(p)
    local op = tostring(p.op or "convert")
    if op == "convert" then
        local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
        if tostring(p.space or "world") == "block" then
            return { success = true, input_space = "block", world = { x = x + 0.5, y = y + 0.5, z = z + 0.5 },
                block = { x = math.floor(x), y = math.floor(y), z = math.floor(z) },
                rule = "block->world center = (bx+0.5, by+0.5, bz+0.5)" }
        end
        return { success = true, input_space = "world", world = { x = x, y = y, z = z },
            block = { x = math.floor(x), y = math.floor(y), z = math.floor(z) },
            rule = "world->block = (floor(x), floor(y), floor(z))" }
    elseif op == "relative" then
        local id = resolve_obj(p.target)
        local ox, oy, oz = read_pos(id)
        if ox == nil then return { success = false, error = "cannot read reference target position" } end
        local forward, right, up = tonumber(p.forward) or 0, tonumber(p.right) or 0, tonumber(p.up) or 0
        local yaw, yawSource = 0, "default(0deg)"
        local A = ugc_service("Actor")
        if A and A.GetFaceDirection then
            local okd, dir = pcall(function() return A:GetFaceDirection(id) end)
            if okd and type(dir) == "table" and type(dir.x) == "number" and type(dir.z) == "number" then
                yaw, yawSource = math.deg(math.atan2(dir.x, dir.z)), "Actor:GetFaceDirection(atan2)"
            end
        end
        if p.yaw_deg ~= nil then yaw = tonumber(p.yaw_deg) or 0; yawSource = "explicit yaw_deg" end
        -- yaw=0 faces +Z, increasing yaw turns clockwise from above: fx=sin(yaw), fz=cos(yaw)
        local fx, fz = math.sin(math.rad(yaw)), math.cos(math.rad(yaw))
        local wx, wy, wz = ox + fx * forward + fz * right, oy + up, oz + fz * forward - fx * right
        return {
            success = true, base_world = { x = ox, y = oy, z = oz }, yaw_deg = yaw, yaw_source = yawSource,
            world = { x = wx, y = wy, z = wz }, block = { x = math.floor(wx), y = math.floor(wy), z = math.floor(wz) },
            convention = "forward 正前方, right 右方, up 向上；block 为所在格整数索引",
        }
    end
    return { success = false, error = "unknown world_coords op: " .. op }
end

function ops.axis_marker(p)
    local op = tostring(p.op or "place")
    local svc = block_service()
    if not svc then return { success = false, error = "UGC Block service not found" } end
    if op == "clear" then
        local group = p.group_id and tostring(p.group_id) or nil
        local cleared, verified = 0, 0
        local gids = {}
        for gid in pairs(M.axis_markers) do if group == nil or gid == group then gids[#gids+1] = gid end end
        for _, gid in ipairs(gids) do
            for _, m in ipairs(M.axis_markers[gid] or {}) do
                local ok, ret = pcall(function() return svc:DestroyBlock(m.x, m.y, m.z, false) end)
                if ok and ret ~= false then
                    cleared = cleared + 1
                    local vok, bid = pcall(function() return svc:GetBlockID(m.x, m.y, m.z) end)
                    if vok and bid == 0 then verified = verified + 1 end
                end
            end
            M.axis_markers[gid] = nil
        end
        return { success = true, cleared = cleared, verified = verified }
    end
    local x, y, z = tonumber(p.x), tonumber(p.y), tonumber(p.z)
    if x == nil then
        local px, py, pz = read_pos(resolve_obj(p.target))
        if px ~= nil then x, y, z = px, py, pz end
    end
    local bx, by, bz = math.floor(x or 0), math.floor(y or 0), math.floor(z or 0)
    local len = math.max(1, math.min(tonumber(p.length) or 3, 32))
    local bid = tonumber(p.blockid) or 605
    local groupId = tostring(p.group_id or ("ax_" .. tostring(os.time()) .. "_" .. tostring(math.floor(os.clock() * 1000) % 100000)))
    local pts = {
        { x = bx, y = by, z = bz, color = 0xFFFFFF, face = 0 },
    }
    for i = 1, len do
        pts[#pts+1] = { x = bx + i, y = by, z = bz, color = 0xFF0000, face = 0 }
        pts[#pts+1] = { x = bx, y = by + i, z = bz, color = 0x00FF00, face = 0 }
        pts[#pts+1] = { x = bx, y = by, z = bz + i, color = 0x0066FF, face = 0 }
    end
    local res = block_apply(pts, { blockid = bid, face = 0 }, "place", true, nil, false)
    M.axis_markers[groupId] = {}
    for _, m in ipairs(pts) do table.insert(M.axis_markers[groupId], { x = m.x, y = m.y, z = m.z }) end
    return {
        success = res.success, group_id = groupId, placed = res.done, verified = res.verified,
        base_block = { x = bx, y = by, z = bz },
        legend = "白=原点 红=+X 绿=+Y(高) 蓝=+Z；清除传 op='clear', group_id=...",
    }
end

function ops.official_tool(p)
    local modName = tostring(p.module or "")
    if not string.match(modName, "^luascript%.") then
        return { success = false, error_code = "INVALID_PARAMS", error = "module 仅允许 luascript. 开头的模块路径" }
    end
    local req = rawget(_G, "require")
    if type(req) ~= "function" then
        return { success = false, error_code = "TOOL_UNAVAILABLE", error = "require 不可用" }
    end
    local okM, mod = pcall(req, modName)
    if not okM or type(mod) ~= "table" then
        return { success = false, error_code = "TOOL_UNAVAILABLE", error = "模块不可用: " .. tostring(mod) }
    end
    local toolName = p.tool_name and tostring(p.tool_name) or nil
    local def = mod
    if toolName and toolName ~= "" then
        def = safeIndex(mod, toolName)
        if def == nil then
            local keys = {}
            for k in pairs(mod) do if type(k) == "string" and #keys < 60 then keys[#keys+1] = k end end
            table.sort(keys)
            return { success = false, error_code = "NOT_FOUND", error = "模块中未找到 " .. toolName .. "，顶层键: " .. table.concat(keys, ",") }
        end
    end
    local args = type(p.args) == "table" and p.args or {}
    local okR, res
    if type(def) == "function" then
        okR, res = pcall(def, args)
    elseif type(def) == "table" and type(def.run) == "function" then
        local runner = def.run
        okR, res = pcall(function() return runner(args) end)
        if not okR then okR, res = pcall(function() return runner(def, args) end) end
    else
        return { success = false, error_code = "NOT_FOUND", error = "目标既不是函数也没有 run 方法" }
    end
    if not okR then return { success = false, error_code = "EXEC_FAILED", error = tostring(res) } end
    return { success = true, module = modName, tool_name = toolName, result = toSafe(res, 6, {}) }
end

local function getCameraObject()
    local cam = rawget(_G, "Camera")
    if cam ~= nil then return cam end
    local caps = rawget(_G, "CameraManager")
    if caps ~= nil then
        local ok, c = callMethod(caps, "GetCamera")
        if ok and c ~= nil then return c end
    end
    return nil
end

function ops.world_to_screen(p)
    local cam = getCameraObject()
    local x, y, z = tonumber(p.x), tonumber(p.y), tonumber(p.z)
    if x == nil then return { success = false, error = "provide x,y,z world coordinates" } end
    z = z or 0
    if cam ~= nil then
        for _, m in ipairs({ "WorldToUIPoint", "WorldToViewportPoint", "WorldToScreenPoint" }) do
            local ok, r1 = callMethod(cam, m, x, y, z)
            if ok and r1 ~= nil then return { success = true, method = "Camera:" .. m, result = toSafe(r1, 4, {}) } end
        end
    end
    return { success = false, error = "no camera projection binding in main Lua state", camera_found = cam ~= nil }
end

-- ---------------------------------------------------------------------------
-- dispatch / help
-- ---------------------------------------------------------------------------
local function sorted_keys(t)
    local ks = {}
    for k in pairs(t) do table.insert(ks, k) end
    for i = 2, #ks do
        local v = ks[i]
        local j = i - 1
        while j >= 1 and ks[j] > v do
            ks[j + 1] = ks[j]
            j = j - 1
        end
        ks[j + 1] = v
    end
    return ks
end

function M.dispatch(op, p)
    local f = ops[op]
    if type(f) ~= "function" then
        return { success = false, error = "unknown native op: " .. tostring(op), available = sorted_keys(ops) }
    end
    local ok, res = pcall(f, type(p) == "table" and p or {})
    if not ok then return { success = false, error = tostring(res) } end
    if type(res) ~= "table" then return { result = res } end
    return res
end

function M.help()
    return { version = M.version, ops = sorted_keys(ops) }
end

return M.version
