-- pragmata_ap.popup_capture_observer: off-by-default, log-only capture of the native get-item popup /
-- acquisition call arguments during normal play.
--
-- Safety pattern (shared with acquisition_observer.lua):
--   * The PRE hook only records; it always returns CALL_ORIGINAL and never touches args. The POST callback is
--     an identity pass-through.
--   * Install is one-shot, only while enabled, once the world is loaded, and only on the build whose
--     app.DropItemContainerObject.acquireItems code pointer equals the pin acquisition_observer.lua uses.
--   * Each target must pass the same metadata check: non-static, exact arity, exact ordered param types
--     (nested types by a fixed pattern), exact declaring type. For a verified non-static method args[1] =
--     thread ctx, args[2] = this, args[2+i] = param i. At fire time `this` must convert to a managed object
--     whose runtime type is exactly the declaring type, or the fire is dropped (counted, `truncated` set).
--   * Not hooked: app.InventoryManager.requestGetItemPopup(uint, app.PerkItemInfo, int, bool) is static
--     (mflags 0x96); a static method has no `this` anchor and cannot be verified the same way.
--   * Reads: sdk.to_int64 on primitive arg slots (low 32 bits for uint/int, low 8 bits for bool); for object
--     args sdk.to_managed_object, the runtime type name and up to 4 known primitive fields via get_field.
--     No game methods are called.
--   * Every hook body runs under pcall; a caught error disables recording (module faulted, hooks stay
--     registered as pass-throughs). Per-method sliding-window rate limit and a bounded ring (RING_CAP events).
--
-- Off by default: _enabled = false, flipped only by M.set_enabled(true) via the entry point's
-- POPUP_CAPTURE_ENABLED constant (false in source). While off nothing is resolved or hooked and observer.lua
-- omits the `popup_capture` key. Output schema "pragmata.popup_capture/1".
--
-- Reward gate (reward_gate.lua; SUPPRESS_REM_GIFT_ENABLED, default off): while popup capture is on, this
-- module's acquireInventoryItemMain hook is the only hook on that method. When the gate flag was latched at
-- install, its PRE also asks the gate about the call; the gate returns nil (CALL_ORIGINAL) for everything
-- except a Cabin Coin grant inside its armed REM hand-in window. Recording here is unaffected.

local _gate = nil
do
    local gok, g = pcall(require, "pragmata_ap.reward_gate")
    if gok and type(g) == "table" then _gate = g end
end
local _gate_on = false

local M = {}

local SCHEMA      = "pragmata.popup_capture/1"
local RING_CAP    = 64
local RATE_MAX    = 8       -- max recorded events per RATE_WINDOW, per method
local RATE_WINDOW = 1.0     -- seconds
local INT32_MIN, INT32_MAX = -2147483648, 2147483647
local UINT32_MAX = 4294967295
local TWO32, TWO31 = 4294967296, 2147483648

-- Build pin (same value as PINNED_CONTAINER_CODE_POINTER in acquisition_observer.lua).
local PIN = { type_name = "app.DropItemContainerObject", name = "acquireItems",
              sig = "acquireItems()", params = {} }
-- The pin is the code pointer of the hooked method on the supported game build.
local PINNED_BUILD_CODE_POINTER = 0x1401B6E40

local OPTIONS_PATTERN  = "^app%.[%w_%./]*[%./]AcquireItemOptions$"
local ITEMINFO_PATTERN = "^app%.[%w_%./]*[%./]ItemInfo$"

-- Known primitive fields read from object args (<= 4 each; nil when unreadable).
local OBJECT_FIELDS = {
    options = { { "ForceMainSlot", "bool" }, { "NotPlayConversation", "bool" },
                { "NotDisplayPopup", "bool" }, { "EnableAdditionalFilamentRate", "bool" } },
    item_info = { { "_ItemID", "u32" }, { "_Quantity", "i32" }, { "_PerkID", "u32" },
                  { "_Count", "i32" } },
}
local FIELD_ORDER = {}
for k, list in pairs(OBJECT_FIELDS) do
    FIELD_ORDER[k] = {}
    for i, f in ipairs(list) do FIELD_ORDER[k][i] = f[1] end
end

local P_U32  = { exact = "System.UInt32", kind = "u32" }
local P_I32  = { exact = "System.Int32", kind = "i32" }
local P_OPTS = { pattern = OPTIONS_PATTERN, kind = "object", fields = "options" }
local P_ITEM = { pattern = ITEMINFO_PATTERN, kind = "object", fields = "item_info" }

local TARGETS = {
    { kind = "hud_request_popup", type_name = "app.HudManager", name = "requestGetItemPopup",
      sig = "requestGetItemPopup(System.UInt32, System.UInt32, System.Int32)",
      params = { P_U32, P_U32, P_I32 } },
    { kind = "hud_rt_notify_popup", type_name = "app.HudUnitManager_RT",
      name = "notifyGetItemPopup", params = { P_ITEM } },
    { kind = "hud_rb_notify_popup", type_name = "app.HudUnitManager_RB",
      name = "notifyGetItemPopup", params = { P_ITEM } },
    { kind = "inventory_acquire_main", type_name = "app.InventoryManager",
      name = "acquireInventoryItemMain",
      sig = "acquireInventoryItemMain(System.UInt32, System.Int32, app.InventoryManager.AcquireItemOptions)",
      params = { P_U32, P_I32, P_OPTS } },
    { kind = "inventory_acquire", type_name = "app.InventoryManager",
      name = "acquireInventoryItem",
      sig = "acquireInventoryItem(System.UInt32, System.Int32, app.InventoryManager.AcquireItemOptions)",
      params = { P_U32, P_I32, P_OPTS } },
    { kind = "gui_first_get", type_name = "app.GuiManager", name = "addConsecutiveFirstGet",
      sig = "addConsecutiveFirstGet(System.UInt32)", params = { P_U32 } },
    { kind = "gui_first_get_menu_open", type_name = "app.GuiManager",
      name = "requestFirstGetMenuTriggerOpenEvent",
      sig = "requestFirstGetMenuTriggerOpenEvent(System.UInt32)", params = { P_U32 } },
}
for _, t in ipairs(TARGETS) do t.method = t.type_name .. "." .. t.name end

local EVENT_ORDER = { "pseq", "kind", "method", "args", "game_timestamp", "phase", "is_playable" }
local ARG_ORDER   = { "kind", "value", "type_name", "fields" }
local BLOCK_ORDER = { "schema", "enabled", "known", "truncated", "boot_id", "next_pseq",
                      "dropped", "armed", "events" }

-- ---------------------------------------------------------------------------
-- State
-- ---------------------------------------------------------------------------
local _enabled = false
local _state = "off"        -- off | pending | armed | partial | failed | faulted
local _blocker = nil
local _attempted = false
local _faulted = false
local _armed = {}           -- kind -> true
local _skip = {}            -- kind -> { [param index] = true } (non-reference-type object params)
local _call_original = nil
local _ring = {}
local _count = 0
local _next_pseq = 0
local _truncated = false
local _dropped = 0
local _rate = {}            -- kind -> { ts = {}, i = 1 } (pre-allocated at load)
local _own_boot_id = nil
local _ctx_phase = nil
local _ctx_playable = nil
local _last_activity = nil   -- os.clock of the last hooked call of any kind (set before rate limiting/ring eviction)

for _, t in ipairs(TARGETS) do _rate[t.kind] = { ts = {}, i = 1 } end

local util = require("pragmata_ap.util")
local clock = util.clock

local function fault(where)
    _faulted = true
    _state = "faulted"
    _blocker = where
end

function M.set_enabled(on)
    _enabled = (on == true)
    if _enabled and _state == "off" then _state = "pending" end
    return _enabled
end

function M.enabled()
    return _enabled
end

function M.install_attempted()
    return _attempted
end

-- ---------------------------------------------------------------------------
-- Install
-- ---------------------------------------------------------------------------
local full_name = util.full_name

local function resolve_method(sdk_, type_name, sig, name)
    local ok, td = pcall(sdk_.find_type_definition, type_name)
    if not ok or td == nil then return nil end
    local md = nil
    if sig ~= nil then
        local ok2, m = pcall(function() return td:get_method(sig) end)
        if ok2 then md = m end
    end
    if md == nil then
        local ok3, m = pcall(function() return td:get_method(name) end)
        if ok3 then md = m end
    end
    return md
end

local function param_matches(name, spec)
    if type(name) ~= "string" then return false end
    if spec.exact ~= nil then return name == spec.exact end
    return string.find(name, spec.pattern) ~= nil
end

-- Non-static, exact arity and ordered param types, exact declaring type; fails closed.
-- Object params are readable only if the param type definition's is_value_type() is exactly
-- false; otherwise the param index is returned in `skipped` and the hook records primitives
-- only (to_managed_object is never called on it).
local function method_ok(md, t)
    local skipped = {}
    local ok, good = pcall(function()
        if md:is_static() ~= false then return false end
        if md:get_num_params() ~= #t.params then return false end
        local pts = md:get_param_types()
        for i, spec in ipairs(t.params) do
            if not param_matches(full_name(pts and pts[i]), spec) then return false end
            if spec.kind == "object" then
                local vok, vt = pcall(function() return pts[i]:is_value_type() end)
                if not (vok and vt == false) then skipped[i] = true end
            end
        end
        return full_name(md:get_declaring_type()) == t.type_name
    end)
    return ok and good == true, skipped
end

local function pin_ok(sdk_, md)
    local ok, addr = pcall(function() return sdk_.to_int64(md:get_function()) end)
    return ok and type(addr) == "number" and addr == PINNED_BUILD_CODE_POINTER
end

local record   -- forward declaration

local function make_pre(sdk_, t)
    local gated = (t.kind == "inventory_acquire_main") and _gate_on
    return function(args)
        _last_activity = clock()
        if _enabled and not _faulted then
            local ok = pcall(record, sdk_, t, args)
            if not ok then fault("hook_error") end
        end
        if gated then
            local gok, r = pcall(_gate.inventory_pre, sdk_, args)
            if gok and r ~= nil then return r end
        end
        return _call_original
    end
end

local function post_identity(retval)
    return retval
end

-- deps = { sdk = <sdk> }. Installs once; never retries.
function M.try_install(deps)
    if not _enabled then return M.status() end
    if _attempted then return M.status() end
    _attempted = true
    local ok = pcall(function()
        local sdk_ = deps and deps.sdk
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function"
                or type(sdk_.to_managed_object) ~= "function"
                or type(sdk_.to_int64) ~= "function" then
            _state, _blocker = "failed", "sdk_unavailable"
            return
        end
        _call_original = sdk_.PreHookResult and sdk_.PreHookResult.CALL_ORIGINAL
        local pmd = resolve_method(sdk_, PIN.type_name, PIN.sig, PIN.name)
        if pmd == nil or not pin_ok(sdk_, pmd) then
            _state, _blocker = "failed", "build_pin_mismatch"
            return
        end
        _gate_on = _gate ~= nil and _gate.wants("rem_gift") == true
        local n = 0
        for _, t in ipairs(TARGETS) do
            local md = resolve_method(sdk_, t.type_name, t.sig, t.name)
            local mok, skipped = false, nil
            if md ~= nil then mok, skipped = method_ok(md, t) end
            if mok then
                _skip[t.kind] = skipped
                local hok = pcall(sdk_.hook, md, make_pre(sdk_, t), post_identity)
                if hok then _armed[t.kind] = true; n = n + 1 end
            end
        end
        if n == #TARGETS then
            _state, _blocker = "armed", nil
        elseif n > 0 then
            _state, _blocker = "partial", "some_targets_unverified"
        else
            _state, _blocker = "failed", "no_target_verified"
        end
    end)
    if not ok then fault("install_error") end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Hook body (runs inside make_pre's pcall)
-- ---------------------------------------------------------------------------
local function rate_ok(kind, now)
    local r = _rate[kind]
    local oldest = r.ts[r.i]
    if oldest ~= nil and (now - oldest) < RATE_WINDOW then return false end
    r.ts[r.i] = now
    r.i = (r.i % RATE_MAX) + 1
    return true
end

local function int_value(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    return v
end

local function prim(sdk_, p, kind)
    local v = int_value(sdk_.to_int64(p))
    if v == nil then return nil end
    if kind == "bool" then return (v % 256) ~= 0 end
    local u = v % TWO32
    if kind == "u32" then return u end
    if u >= TWO31 then return u - TWO32 end
    return u
end

local function field_value(v, kind)
    if kind == "bool" then
        if type(v) == "boolean" then return v end
        return nil
    end
    v = int_value(v)
    if v == nil then return nil end
    if kind == "u32" and v >= 0 and v <= UINT32_MAX then return v end
    if kind == "i32" and v >= INT32_MIN and v <= INT32_MAX then return v end
    return nil
end

local function get_field(obj, name)
    return obj:get_field(name)
end

-- Fills `entry` for an object arg. Runs under the caller's pcall.
local function read_object(sdk_, p, spec, entry)
    local raw = int_value(sdk_.to_int64(p))
    if raw == 0 then entry.value = false; return end            -- null reference
    local obj = sdk_.to_managed_object(p)
    if obj == nil then return end                               -- unreadable
    entry.value = true
    local tn = full_name(obj:get_type_definition())
    entry.type_name = tn
    if tn == nil or string.find(tn, spec.pattern) == nil then return end
    local fields = { __order = FIELD_ORDER[spec.fields] }
    for _, f in ipairs(OBJECT_FIELDS[spec.fields]) do
        local ok, v = pcall(get_field, obj, f[1])
        if ok then fields[f[1]] = field_value(v, f[2]) end
    end
    entry.fields = fields
end

local function commit(ev)
    ev.pseq = _next_pseq
    _next_pseq = _next_pseq + 1
    if _count < RING_CAP then
        _count = _count + 1
        _ring[_count] = ev
    else
        for i = 2, _count do _ring[i - 1] = _ring[i] end
        _ring[_count] = ev
    end
end

local function drop()
    _truncated = true
    _dropped = _dropped + 1
end

record = function(sdk_, t, args)
    if args == nil then drop(); return end
    local this = sdk_.to_managed_object(args[2])
    if this == nil or full_name(this:get_type_definition()) ~= t.type_name then
        drop(); return
    end
    local now = clock()
    if not rate_ok(t.kind, now) then drop(); return end
    local list = {}
    for i, spec in ipairs(t.params) do
        local p = args[2 + i]
        local entry = { kind = spec.kind, value = nil, type_name = nil, fields = nil,
                        __order = ARG_ORDER }
        local sk = _skip[t.kind]
        if spec.kind == "object" and sk ~= nil and sk[i] then
            entry.value = nil   -- value-type/unknown param: never convert
        elseif spec.kind == "object" then
            local ok = pcall(read_object, sdk_, p, spec, entry)
            if not ok then entry.value, entry.type_name, entry.fields = nil, nil, nil end
        else
            entry.value = prim(sdk_, p, spec.kind)
        end
        list[i] = entry
    end
    commit({
        pseq = nil, kind = t.kind, method = t.method, args = list,
        game_timestamp = math.floor(now * 1000),
        phase = _ctx_phase, is_playable = _ctx_playable,
        __order = EVENT_ORDER,
    })
end

-- ---------------------------------------------------------------------------
-- Poll-side API (observer.build_snapshot, <= 2 Hz)
-- ---------------------------------------------------------------------------
function M.sample_context(ctx)
    local ok = pcall(function()
        local phase, playable = nil, nil
        local gm = ctx and ctx.game_mode
        if type(gm) == "table" then
            local p = gm.current_phase
            if type(p) == "number" and p == math.floor(p) and p >= INT32_MIN and p <= INT32_MAX then
                phase = p
            end
            if type(gm.is_playable) == "boolean" then playable = gm.is_playable end
        end
        _ctx_phase, _ctx_playable = phase, playable
    end)
    if not ok then fault("context_error") end
end

local function armed_list()
    local kinds = {}
    for _, t in ipairs(TARGETS) do
        if _armed[t.kind] then kinds[#kinds + 1] = t.kind end
    end
    return kinds
end

local function disabled_block(boot_id)
    return {
        schema = SCHEMA, enabled = false, known = false, truncated = false,
        boot_id = boot_id, next_pseq = 0, dropped = 0, armed = {}, events = {},
        __order = BLOCK_ORDER,
    }
end

function M.block(boot_id)
    if type(boot_id) ~= "string" then
        if _own_boot_id == nil then
            _own_boot_id = string.format("pop-%d", math.floor(clock() * 1000))
        end
        boot_id = _own_boot_id
    end
    if not _enabled then return disabled_block(boot_id) end
    local ok, b = pcall(function()
        local events = {}
        for i = 1, _count do events[i] = _ring[i] end
        return {
            schema = SCHEMA, enabled = true,
            known = (_state == "armed" or _state == "partial") and not _faulted,
            truncated = _truncated, boot_id = boot_id, next_pseq = _next_pseq,
            dropped = _dropped, armed = armed_list(), events = events,
            __order = BLOCK_ORDER,
        }
    end)
    if ok then return b end
    fault("block_error")
    local d = disabled_block(boot_id)
    d.enabled = true
    return d
end

local function skipped_list()
    local out = {}
    for _, t in ipairs(TARGETS) do
        local sk = _skip[t.kind]
        if sk ~= nil then
            for i = 1, #t.params do
                if sk[i] then out[#out + 1] = t.kind .. ":" .. i end
            end
        end
    end
    return out
end

-- Read-only: (os.clock of the last hooked popup/first-get/menu call of any kind or nil if none seen,
-- hooks armed). Used by the session grant runner's weapon UI-quiet gate (fail closed unless armed).
function M.last_activity_clock()
    local armed = (_state == "armed" or _state == "partial") and not _faulted
    return _last_activity, armed
end

function M.status()
    return {
        skipped_value_type = skipped_list(),
        enabled = _enabled, state = _state, blocker = _blocker, armed_kinds = armed_list(),
        faulted = _faulted, retained = _count, next_pseq = _next_pseq,
        truncated = _truncated, dropped = _dropped,
    }
end

M._internals = {
    SCHEMA = SCHEMA, RING_CAP = RING_CAP, RATE_MAX = RATE_MAX, RATE_WINDOW = RATE_WINDOW,
    TARGETS = TARGETS, OBJECT_FIELDS = OBJECT_FIELDS,
    PINNED_BUILD_CODE_POINTER = PINNED_BUILD_CODE_POINTER,
}

return M
