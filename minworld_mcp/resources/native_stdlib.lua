-- native_stdlib.lua — helper op library for the injected native bridge (dev-mode only).
--
-- Deployed by minworld_mcp.native_ops into an isolated registry-backed Lua session
-- (never into _G), so it does not leak into map save data and survives only inside the
-- bridge session. Every op returns a plain Lua table that the bridge serializes to JSON.
-- Only public game Lua APIs (Player / Actor / GameObject / Model / Block / Item / Chat) are used.
--
-- The loader executes this chunk inside the session environment; session `__index` is _G.

__MW = {}
local M = __MW
M.version = "1.3"
M.ops = {}
local ops = M.ops

local function host_uin()
    local ok, uin = pcall(function() return Player:GetHostUin() end)
    if ok then return uin end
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
    local ok, obj = pcall(function() return GameObject:FindObject(objId) end)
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
        host_uin = okUin and uin or nil,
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
function ops.player_pos(p)
    local id = resolve_obj(p.target)
    local ok1, pos = pcall(function() return Actor:GetPosition(id) end)
    if ok1 and pos ~= nil then return { success = true, target = id, pos = vec3(pos) } end
    local ok2, pos2 = pcall(function() return Player:GetPosition(id) end)
    if ok2 and pos2 ~= nil then return { success = true, target = id, pos = vec3(pos2) } end
    return { success = false, target = id, error = "position query failed" }
end

function ops.teleport(p)
    local id = resolve_obj(p.target)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local tries = {
        { "Player:SetPosition(id,x,y,z)", function() return Player:SetPosition(id, x, y, z) end },
        { "Player:SetPosition(id,vec)", function() return Player:SetPosition(id, { x = x, y = y, z = z }) end },
        { "Actor:SetPosition(id,x,y,z)", function() return Actor:SetPosition(id, x, y, z) end },
        { "Actor:SetPosition(id,vec)", function() return Actor:SetPosition(id, { x = x, y = y, z = z }) end },
    }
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
    local ok = pcall(function() Chat:SendSystemMsg(msg) end)
    return { success = ok, msg = msg }
end

-- ---------------------------------------------------------------------------
-- blocks (Official UGC3.0 framework service; block coordinates are integers:
--   x = east(+)/west(-), y = up(+), z = south(+)/north(-); FaceDir: 0 west, 1 east,
--   2 south, 3 north, 4 down, 5 up; color = 0xRRGGBB for color blocks, -1 = default)
-- The engine Lua state exposes the UGC framework modules through package.loaded;
-- the global `Block` table only exists inside the sandbox script environment.
-- ---------------------------------------------------------------------------
local function block_service()
    local pl = package and package.loaded
    if type(pl) == "table" then
        local m = pl["luascript.ugc.framework.services.Block"]
        if type(m) == "table" and type(m.PlaceBlock) == "function" then return m end
    end
    if type(Block) == "table" and type(Block.PlaceBlock) == "function" then return Block end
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
            local ok, ret = pcall(function() return Actor:ChangeCustomModel(id, m) end)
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
    local ok2 = pcall(function() Actor:PlayAnim(id, tag) end)
    return { success = ok2, method = "Actor:PlayAnim", anim = tag }
end

function ops.recover_model(p)
    local id = resolve_obj(p.target)
    local ok, ret = pcall(function() return Actor:RecoverinitialModel(id) end)
    return { success = ok and ret ~= false, target = id }
end

function ops.spawn_prefab(p)
    local x, y, z = tonumber(p.x) or 0, tonumber(p.y) or 0, tonumber(p.z) or 0
    local num = tonumber(p.num) or 1
    local trigger = p.trigger == true
    local worldId = p.world_id and tonumber(p.world_id) or nil

    if type(p.prefab_id) == "string" and not tonumber(p.prefab_id) then
        local out = {}
        for _ = 1, num do
            local ok, obj = pcall(function() return GameObject:CreatePrefabInst(p.prefab_id, worldId, x, y, z, trigger) end)
            if ok and obj then
                local okId, oid = pcall(function() return obj:GetId() end)
                table.insert(out, okId and oid or tostring(obj))
            end
        end
        return { success = #out > 0, method = "GameObject:CreatePrefabInst", objids = out }
    end

    local prefabId = tonumber(p.prefab_id) or p.prefab_id
    if p.asset_id and type(Mod) == "table" and type(Mod.GetCfgIdByAssetId) == "function" then
        local okA, cfg = pcall(function() return Mod:GetCfgIdByAssetId(tostring(p.asset_id)) end)
        if okA and cfg then prefabId = cfg end
    end
    local objType = p.object_type
    if type(objType) == "string" and type(ObjType) == "table" then
        objType = ObjType[objType] or tonumber(objType)
    end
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
    return {
        success = ok and #ids > 0, method = "GameObject:CreatePrefab",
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
    local ok1, ret1 = pcall(function()
        return Item:AddSubModelPart(instId, partName, boneName, modelStr, offset, rot, scale)
    end)
    if ok1 then
        return { success = ret1 ~= false, method = "Item:AddSubModelPart(vec)", accepted = ret1 ~= false }
    end
    local ok2, ret2 = pcall(function() return Item:AddSubModelPart(instId, partName, boneName, modelStr) end)
    return { success = ok2 and ret2 ~= false, method = "Item:AddSubModelPart(basic)", accepted = ok2 and ret2 ~= false }
end

function ops.item_del_part(p)
    local instId = tonumber(p.inst_id) or p.inst_id
    local key = p.part_name or p.index or 1
    local ok, ret = pcall(function() return Item:DeleteSubModelPart(instId, key) end)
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
