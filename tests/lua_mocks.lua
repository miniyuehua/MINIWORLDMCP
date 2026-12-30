-- Pure-Lua mocks for testing bridge.lua without external game or Python callbacks.
__sandbox_root = "__SANDBOX_ROOT__"
__placed_count = 0
__changed_models = {}
__msg_log = {}

-- Minimal pure-Lua JSON encode/decode (for deterministic in-Lua tests)
local escape_map = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t', ['\b'] = '\\b', ['\f'] = '\\f' }
local function esc_str(s)
    return '"' .. string.gsub(s, '["\\%z\1-\31]', function(c)
        return escape_map[c] or string.format("\\u%04x", string.byte(c))
    end) .. '"'
end
local function is_array(t)
    local n = 0
    for k in pairs(t) do
        if type(k) ~= "number" then return false end
        n = n + 1
    end
    for i = 1, n do if rawget(t, i) == nil then return false end end
    return true, n
end
local function encode(v, seen)
    local tv = type(v)
    if tv == "nil" then return "null"
    elseif tv == "boolean" then return v and "true" or "false"
    elseif tv == "number" then return string.format("%.14g", v)
    elseif tv == "string" then return esc_str(v)
    elseif tv == "table" then
        if seen[v] then error("cycle") end
        seen[v] = true
        local parts = {}
        local arr, n = is_array(v)
        if arr and next(v) ~= nil then
            for i = 1, n do table.insert(parts, encode(v[i], seen)) end
            seen[v] = nil
            return "[" .. table.concat(parts, ",") .. "]"
        else
            for k, val in pairs(v) do
                local key = type(k) == "number" and tostring(k) or tostring(k)
                table.insert(parts, esc_str(key) .. ":" .. encode(val, seen))
            end
            seen[v] = nil
            return "{" .. table.concat(parts, ",") .. "}"
        end
    else
        return esc_str(tostring(v))
    end
end

local function decode(str)
    local pos = 1
    local function skip_ws()
        local _, e = string.find(str, "^%s*", pos)
        pos = (e or pos - 1) + 1
    end
    local parse_val
    local function parse_str()
        pos = pos + 1 -- skip opening quote
        local out = {}
        while pos <= #str do
            local c = string.sub(str, pos, pos)
            if c == '"' then pos = pos + 1; return table.concat(out) end
            if c == "\\" then
                local nx = string.sub(str, pos + 1, pos + 1)
                local map = { ['"'] = '"', ['\\'] = '\\', ['/'] = '/', n = '\n', r = '\r', t = '\t', b = '\b', f = '\f' }
                if nx == 'u' then
                    local hex = string.sub(str, pos + 2, pos + 5)
                    local code = tonumber(hex, 16) or 63
                    if code < 128 then table.insert(out, string.char(code))
                    else table.insert(out, "?") end
                    pos = pos + 6
                else
                    table.insert(out, map[nx] or nx)
                    pos = pos + 2
                end
            else
                table.insert(out, c)
                pos = pos + 1
            end
        end
        error("unterminated string")
    end
    parse_val = function()
        skip_ws()
        local c = string.sub(str, pos, pos)
        if c == '"' then return parse_str()
        elseif c == "{" then
            pos = pos + 1
            local t = {}
            skip_ws()
            if string.sub(str, pos, pos) == "}" then pos = pos + 1; return t end
            while true do
                skip_ws()
                local k = parse_str()
                skip_ws()
                assert(string.sub(str, pos, pos) == ":", "expected :")
                pos = pos + 1
                t[k] = parse_val()
                skip_ws()
                local sep = string.sub(str, pos, pos)
                pos = pos + 1
                if sep == "}" then return t end
                assert(sep == ",", "expected ,")
            end
        elseif c == "[" then
            pos = pos + 1
            local t = {}
            skip_ws()
            if string.sub(str, pos, pos) == "]" then pos = pos + 1; return t end
            while true do
                table.insert(t, parse_val())
                skip_ws()
                local sep = string.sub(str, pos, pos)
                pos = pos + 1
                if sep == "]" then return t end
                assert(sep == ",", "expected ,")
            end
        elseif string.sub(str, pos, pos + 3) == "true" then pos = pos + 4; return true
        elseif string.sub(str, pos, pos + 4) == "false" then pos = pos + 5; return false
        elseif string.sub(str, pos, pos + 3) == "null" then pos = pos + 4; return nil
        else
            local num = string.match(str, "^%-?%d+%.?%d*[eE]?[%+%-]?%d*", pos)
            assert(num, "invalid json at pos " .. pos .. ": " .. string.sub(str, pos, pos + 20))
            pos = pos + #num
            return tonumber(num)
        end
    end
    return parse_val()
end

json = { encode = function(t) return encode(t, {}) end, decode = function(s) return decode(s) end }

-- Mock game APIs (all called with colon syntax like official UGC3.0 docs)
local real_open = io.open
io.open = function(path, mode)
    local p = string.gsub(tostring(path), "\\", "/")
    if __sandbox_root ~= "" then
        local allowed = false
        local target = p
        if string.sub(p, 1, #__sandbox_root) == __sandbox_root then
            allowed = true
        elseif not string.match(p, "^[A-Za-z]:") and string.sub(p, 1, 1) ~= "/" then
            allowed = true
            target = __sandbox_root .. "/" .. p
        end
        if not allowed then return nil, "sandbox denied" end
        return real_open(target, mode)
    end
    if mode and string.sub(mode, 1, 1) ~= "r" and string.sub(p, 1, 12) == "C:/Forbidden" then
        return nil, "denied"
    end
    return real_open(p, mode)
end

Player = {
    GetHostUin = function(self) return 1528213181 end,
    GetPosition = function(self, id) return {x = 1, y = 2, z = 3} end,
    SetPosition = function(self, id, a, b, c) return true end,
}
Chat = { SendSystemMsg = function(self, msg) table.insert(__msg_log, tostring(msg)) end }
Actor = {
    GetPosition = function(self, id) return {x = 10, y = 20, z = 30} end,
    GetFaceYaw = function(self, id) return 0 end,
    SetPosition = function(self, id, x, y, z) return true end,
    ChangeCustomModel = function(self, id, m)
        table.insert(__changed_models, m)
        if type(m) == "string" and string.find(m, "UGCObj_123456789012", 1, true) then return true end
        return false
    end,
    RecoverinitialModel = function(self, id) return true end,
    PlayAnim = function(self, id, a) return true end,
}
local modelState = { model = "mob_3101" }
local mc = {
    SetCustomModel = function(self, v) return true end,
    SetModel = function(self, m) modelState.model = m end,
    GetModel = function(self) return modelState.model end,
    PlayAni = function(self, tag, speed, loop) return true end,
    AddAnchorMeshItemForTrigger = function(self, m, bone, pos, scale, rot, name) end,
    AddAnchorMeshItemWithParam = function(self, m, anchor, pt) return 1 end,
}
GameObject = {
    FindObject = function(self, id)
        return {
            GetComponent = function(self2, name) return name == "Model" and mc or nil end,
            GetId = function(self2) return 999 end,
        }
    end,
    CreatePrefab = function(self, ...) return {1001, 1002} end,
    CreatePrefabInst = function(self, ...) return { GetId = function(self2) return 1003 end } end,
}
Block = {
    PlaceBlock = function(self, blockid, x, y, z, face, color, wid, trig)
        if trig ~= false then error("btrigger must be false for batch") end
        __placed_count = __placed_count + 1
        return true
    end,
}
Item = {
    AddSubModelPart = function(self, ...) return true end,
    DeleteSubModelPart = function(self, ...) return true end,
}
Mod = { GetCfgIdByAssetId = function(self, s) return 8888 end }
ObjType = { Mob = 1 }

if __sandbox_root ~= "" then
    getStdioRoot = function() return __sandbox_root end
end

-- ============================================================================
-- Mock FGUI 引擎对象（tolower/驼峰小写方法名与 tolua 底层绑定一致，0-based 子索引）
-- 坐标空间：fgui 逻辑空间 1280x720
-- ============================================================================
__simulated_clicks = {}
__import_btn_clicks = 0
UIEventType = { TextChange = "TextChange" }

local function newNode(opts)
    local n = {
        _name = opts.name or "", _text = opts.text or "",
        _x = opts.x or 0, _y = opts.y or 0, _w = opts.w or 40, _h = opts.h or 20,
        _parent = nil, _kids = opts.kids or {}, _visible = true, touchable = opts.touchable ~= false,
        _cls = opts.cls or "GButton", cls = opts.cls or "GButton",
    }
    for i, k in ipairs(n._kids) do k._parent = n end
    function n:getName() return self._name end
    function n:getText() return self._text end
    function n:getTitle() return "" end
    function n:setText(t) self._text = t; return true end
    function n:setTitle(t) self._text = t; return true end
    function n:getX() return self._x end
    function n:getY() return self._y end
    function n:getWidth() return self._w end
    function n:getHeight() return self._h end
    function n:getParent() return self._parent end
    function n:getNumChildren() return #self._kids end
    function n:getChildAt(i) return self._kids[i + 1] end
    function n:isVisible() return self._visible end
    function n:localToGlobal(pt)
        local gx, gy = self._x, self._y
        local p = self._parent
        while p ~= nil do gx = gx + p._x; gy = gy + p._y; p = p._parent end
        return { x = gx + (pt and pt.x or 0), y = gy + (pt and pt.y or 0) }
    end
    function n:setPosition(x, y) self._x, self._y = x, y end
    function n:removeFromParent()
        if self._parent then
            for i, k in ipairs(self._parent._kids) do
                if k == self then table.remove(self._parent._kids, i); break end
            end
        end
    end
    if opts.cls == "GTextInput" then
        n._fuiIn = { _txt = "", setText = function(_, t) n._fuiIn._txt = t; n._text = t end }
        function n:getFuiInput() return self._fuiIn end
    end
    return n
end

__btn_import = newNode({ name = "btn_import", text = "导入外部资源", x = 80, y = 60, w = 200, h = 40, cls = "GButton" })
local panel = newNode({ name = "panel_res", x = 100, y = 80, w = 600, h = 500, cls = "GComponent", kids = {
    newNode({ name = "btn_res", text = "资源库", x = 40, y = 30, w = 120, h = 36, cls = "GButton" }),
    __btn_import,
    newNode({ name = "input_search", text = "", x = 10, y = 180, w = 260, h = 32, cls = "GTextInput" }),
} })
local rootKids = {
    panel,
    newNode({ name = "btn_danger", text = "删除资源", x = 20, y = 20, w = 120, h = 30, cls = "GButton" }),
}

local proc = {
    simulateClick = function(self, node)
        table.insert(__simulated_clicks, node._name)
        if node == __btn_import then __import_btn_clicks = __import_btn_clicks + 1 end
        return true
    end,
}

GRoot = {
    getWidth = function(self) return 1280 end,
    getHeight = function(self) return 720 end,
    getNumChildren = function(self) return #rootKids end,
    getChildAt = function(self, i) return rootKids[i + 1] end,
    getInputProcessor = function(self) return proc end,
    getObjByPos = function(self, pt)
        local function hit(n)
            local r = n:localToGlobal({x = 0, y = 0})
            for i = #n._kids, 1, -1 do
                local sub = hit(n._kids[i])
                if sub then return sub end
            end
            if pt.x >= r.x and pt.x <= r.x + n._w and pt.y >= r.y and pt.y <= r.y + n._h then return n end
            return nil
        end
        for i = #rootKids, 1, -1 do
            local s = hit(rootKids[i])
            if s then return s end
        end
        return nil
    end,
    addChild = function(self, n) table.insert(rootKids, n) end,
}
__root_kids = rootKids

Camera = {
    WorldToViewportPoint = function(self, x, y, z) return { x = x * 2, y = y * 2, z = 1 }, true end,
}

__periodic_fn = nil
__make_host = function()
    local host = {}
    function host:DoPeriodicTask(fn, interval, delay)
        __periodic_fn = fn
        __interval = interval
    end
    return host
end
