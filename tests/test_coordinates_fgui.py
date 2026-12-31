"""Real Lua 5.1 / LuaJIT tests for native_stdlib.lua 1.4 in the engine main-state shape.

Mirrors what the injected native bridge sees on the real game main Lua state:
- Sandbox globals (Block / Player / Actor) are nil.
- Official UGC framework services live in package.loaded["luascript.ugc.framework.services.*"].
- Actor:GetPosition returns multiple numbers (x, y, z), not a table.
- GRoot is a table requiring GRoot.getInstance(GRoot), numChildren is a method,
  getChildAt is 0-based, localToGlobal accepts a single {x, y} table.
"""
from __future__ import annotations

from lupa.lua51 import LuaRuntime as Lua51Runtime
from lupa.luajit21 import LuaRuntime as LuaJITRuntime

from minworld_mcp import native_ops

MOCK_ENV = r"""
-- Explicitly keep sandbox globals nil (UGC3.0 main state reality)
Block, Player, Actor = nil, nil, nil

local cells = {}
local function ckey(x, y, z) return tostring(x) .. "," .. tostring(y) .. "," .. tostring(z) end

local BlockSvc = {}
function BlockSvc:GetBlockID(x, y, z) return cells[ckey(x, y, z)] or 0 end
function BlockSvc:GetBlockDir(x, y, z) return 0 end
function BlockSvc:GetBlockData(x, y, z) return 0 end
function BlockSvc:PlaceBlock(id, x, y, z, face, color)
    local key = ckey(x, y, z)
    local prev = cells[key] or 0
    -- Engine quantizes colored 605 + 0xFF0000 into pre-dyed block 610
    if color and color ~= -1 and color == 16711680 then
        cells[key] = 610
    else
        cells[key] = id
    end
    if cells[key] ~= prev then cells[key] = cells[key] end
    return true
end
function BlockSvc:ReplaceBlock(id, x, y, z, face, color)
    return self:PlaceBlock(id, x, y, z, face, color)
end
function BlockSvc:DestroyBlock(x, y, z, drop)
    cells[ckey(x, y, z)] = 0
    return true
end
package.loaded["luascript.ugc.framework.services.Block"] = BlockSvc

local PlayerSvc = {}
function PlayerSvc:GetHostUin() return 1528213181 end
-- Note: Player service deliberately has NO GetPosition in main state.
package.loaded["luascript.ugc.framework.services.Player"] = PlayerSvc

__moved_to = nil
local ActorSvc = {}
function ActorSvc:GetPosition(uin)
    if uin == 1528213181 then return 10.5, 20, 30.25 end
    return 1, 2, 3
end
function ActorSvc:GetFaceDirection(uin) return { x = 0, y = 0, z = 1 } end
function ActorSvc:SetPosition(uin, x, y, z)
    if type(x) ~= "number" then return false end
    __moved_to = { x = x, y = y, z = z }
    return true
end
package.loaded["luascript.ugc.framework.services.Actor"] = ActorSvc

__clicks = {}
local function makeNode(cls, name, text, gx, gy, w, h)
    local node = {
        cls = cls, _name = name, _text = text,
        _gx = gx, _gy = gy, _w = w, _h = h, _parent = nil,
        children = {}, touchable = true,
    }
    function node:getWidth() return self._w end
    function node:getHeight() return self._h end
    function node:numChildren() return #self.children end
    function node:getChildAt(i) return self.children[i + 1] end
    function node:getName() return self._name end
    function node:getText() return self._text end
    function node:setText(t) self._text = t return true end
    function node:getParent() return self._parent end
    function node:isVisible() return true end
    function node:localToGlobal(pt) return { x = self._gx + pt.x, y = self._gy + pt.y } end
    return node
end

local proc = {}
function proc:simulateClick(node)
    __clicks[node._name] = (__clicks[node._name] or 0) + 1
    return true
end

__root = makeNode("GComponent", "root", "", 0, 0, 1280, 720)
function __root:getInputProcessor() return proc end
__root.getObjByPos = function(self, pt)
    local function find(n)
        for i = #n.children, 1, -1 do
            local hit = find(n.children[i])
            if hit then return hit end
        end
        if pt.x >= n._gx and pt.x < n._gx + n._w and pt.y >= n._gy and pt.y < n._gy + n._h then return n end
        return nil
    end
    return find(self)
end

__panel = makeNode("GComponent", "panel", "", 100, 80, 400, 300)
__btn_import = makeNode("GButton", "btn_import", "导入外部资源", 180, 140, 120, 40)
__input = makeNode("GTextInput", "input_path", "", 180, 200, 200, 32)
__btn_del = makeNode("GButton", "btn_del", "删除资源", 500, 500, 100, 40)

local function addChild(parent, child)
    child._parent = parent
    table.insert(parent.children, child)
end
addChild(__root, __panel)
addChild(__root, __btn_del)
addChild(__panel, __btn_import)
addChild(__panel, __input)

-- GRoot is a table wrapper (must be resolved via getInstance(GRoot))
_G.GRoot = { getInstance = function(self) return __root end }

package.preload["luascript.ugc.mcp.tools.TestTools"] = function()
    return { ping_tool = function(args) return { echo = args.msg, n = 3 } end }
end
"""


def _to_py(v):
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if hasattr(v, "items"):
        items = list(v.items())
        keys = [k for k, _ in items]
        if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [_to_py(v[i]) for i in range(1, len(keys) + 1)]
        return {_to_py(k): _to_py(val) for k, val in items}
    return v


def _run_case(runtime_cls):
    L = runtime_cls()
    L.execute(MOCK_ENV)
    L.execute(native_ops.stdlib_source())
    mw = L.globals()["__MW"]

    def dispatch(op, params=None):
        # Convert to genuine Lua tables (bridge JSON parser produces Lua tables, not Python dict userdata).
        return _to_py(mw.dispatch(op, L.table_from(params or {}, recursive=True)))

    assert dispatch("ping")["version"] == "1.4.1"

    # 1. FGUI probe & global logical rect via GRoot table -> getInstance + method numChildren + 0-based getChildAt
    pr = dispatch("ui_probe")
    assert pr["success"] and pr["caps"]["fgui_roots"] == 1, pr
    assert pr["roots"][0]["w"] == 1280 and pr["roots"][0]["h"] == 720 and pr["roots"][0]["simulateClick"] is True

    f = dispatch("ui_find", {"text": "导入外部资源"})
    assert f["count"] == 1, f
    m = f["matches"][0]
    assert m["path"] == "groot/0/0" and m["rect"]["x"] == 180 and m["rect"]["y"] == 140, m

    # Hit test uses global coords and returns path
    hit = dispatch("ui_hit", {"x": 200, "y": 150})
    assert hit["success"] and hit["target"]["name"] == "btn_import", hit

    # 2. Engine-internal simulateClick bypasses UIPI
    act = dispatch("ui_act", {"target": m, "op": "click"})
    assert act["success"] and act["bypass_uipi"] is True and act["method"] == "InputProcessor:simulateClick", act
    assert _to_py(L.globals()["__clicks"]["btn_import"]) == 1

    # 3. Sensitive-word guard
    fd = dispatch("ui_find", {"text": "删除资源"})
    target_d = fd["matches"][0]
    guard = dispatch("ui_act", {"target": target_d, "op": "click"})
    assert guard["success"] is False and guard["error_code"] == "CONFIRM_REQUIRED", guard
    ok_guard = dispatch("ui_act", {"target": target_d, "op": "click", "confirm": True})
    assert ok_guard["success"] is True

    # 4. Input box set
    fi = dispatch("ui_find", {"cls": "GTextInput"})
    s_act = dispatch("ui_act", {"target": fi["matches"][0], "op": "set", "text": "sword.glb"})
    assert s_act["success"] is True and s_act["text_applied"] == "sword.glb", s_act

    # 5. STALE_REF protection when node identity changes at old path
    L.execute("__btn_import._name = 'btn_other'")
    stale = dispatch("ui_act", {"target": m, "op": "click"})
    assert stale["success"] is False and stale["error_code"] == "STALE_REF", stale

    # 6. Coordinate conversion round-trip (fgui 1280x720 -> client_px 1920x1080, origin 32,48)
    conv = dispatch("ui_coord_convert", {
        "space": "fgui", "x": 640, "y": 360,
        "client_w": 1920, "client_h": 1080, "client_origin_x": 32, "client_origin_y": 48,
    })
    assert conv["success"]
    assert abs(conv["client_px"]["x"] - 960) < 1e-6 and abs(conv["client_px"]["y"] - 540) < 1e-6, conv
    assert abs(conv["screen_px"]["x"] - 992) < 1e-6 and abs(conv["screen_px"]["y"] - 588) < 1e-6, conv
    back = dispatch("ui_coord_convert", {
        "space": "screen_px", "x": 992, "y": 588,
        "client_w": 1920, "client_h": 1080, "client_origin_x": 32, "client_origin_y": 48,
    })
    assert abs(back["fgui"]["x"] - 640) < 1e-6 and abs(back["fgui"]["y"] - 360) < 1e-6, back

    # 7. Player position via package.loaded Actor service with multi-return numbers
    pp = dispatch("player_pos", {"target": "host_player"})
    assert pp["success"] and pp["pos"] == {"x": 10.5, "y": 20, "z": 30.25}, pp

    # 8. Teleport via Actor service
    tp = dispatch("teleport", {"target": "host_player", "x": 11, "y": 22, "z": 33})
    assert tp["success"] and tp["method"] == "Actor:SetPosition(x,y,z)"

    # 9. Block read/write/remove closed loop with colored quantization + readback verify
    b0 = dispatch("block_get", {"x": 1, "y": 60, "z": 2})
    assert b0["success"] and b0["blockid"] == 0
    pb = dispatch("place_batch", {"blocks": [{"x": 1, "y": 60, "z": 2}], "blockid": 605, "color": 16711680, "verify": True})
    assert pb["success"] and pb["done"] == 1 and pb["verified"] == 1 and pb["recolored"] == 1, pb
    b1 = dispatch("block_get", {"x": 1, "y": 60, "z": 2})
    assert b1["blockid"] == 610, b1
    rm = dispatch("block_remove", {"blocks": [{"x": 1, "y": 60, "z": 2}]})
    assert rm["success"] and rm["done"] == 1 and rm["verified"] == 1, rm
    assert dispatch("block_get", {"x": 1, "y": 60, "z": 2})["blockid"] == 0

    # 10. World/block coordinate spaces & relative yaw convention (yaw=0 -> forward +Z)
    c1 = dispatch("world_coords", {"op": "convert", "space": "block", "x": 1, "y": 2, "z": 3})
    assert c1["world"] == {"x": 1.5, "y": 2.5, "z": 3.5}
    rel = dispatch("world_coords", {"op": "relative", "target": "host_player", "forward": 3, "right": 0, "up": 1})
    assert abs(rel["world"]["x"] - 10.5) < 1e-6 and abs(rel["world"]["y"] - 21) < 1e-6 and abs(rel["world"]["z"] - 33.25) < 1e-6, rel

    # 11. Axis marker place & clear with verified deletion
    mk = dispatch("axis_marker", {"op": "place", "x": 10, "y": 20, "z": 30, "length": 2})
    assert mk["success"] and mk["placed"] == 7 and mk["verified"] == 7, mk
    mc = dispatch("axis_marker", {"op": "clear", "group_id": mk["group_id"]})
    assert mc["cleared"] == 7 and mc["verified"] == 7, mc

    # 12. official_tool whitelist & invocation
    bad = dispatch("official_tool", {"module": "os"})
    assert bad["success"] is False and bad["error_code"] == "INVALID_PARAMS"
    ot = dispatch("official_tool", {"module": "luascript.ugc.mcp.tools.TestTools", "tool_name": "ping_tool", "args": {"msg": "hi"}})
    assert ot["success"] and ot["result"]["echo"] == "hi" and ot["result"]["n"] == 3, ot


def test_stdlib_ops_lua51():
    _run_case(Lua51Runtime)


def test_stdlib_ops_luajit():
    # LuaJIT on Windows unwinds Lua errors via SEH code 0xE24C4A02, which Python's faulthandler
    # logs as a "Windows fatal exception" even when caught by Lua pcall. Mute faulthandler locally.
    import faulthandler
    faulthandler.disable()
    try:
        _run_case(LuaJITRuntime)
    finally:
        faulthandler.enable()
