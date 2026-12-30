-- pragmata_ap.acquisition_observer: off-by-default, read-only observation of container and treasure acquisition hooks.
-- Hooks app.DropItemContainerObject.acquireItems() and app.TreasureBoxPropDriver.onItemDropEvent(via.GameObject).
-- The PRE callback reads the object's runtime type and position, the current scene and game-mode context and the
-- PropSpawnParam spawn id, and appends a primitives-only event to a bounded ring; the POST callback is an identity
-- pass-through.
-- Called by observer.lua (block, sample_context). Output: observer.json block acquisitions (schema
-- pragmata.acquisitions/2). It owns the only acquireItems hook: with the gate flag on (latched at install) the PRE
-- also hands reward_gate.lua the spawn id, position and object (read inside the PRE only, never kept), and the POST
-- closes the gate window. The gate never changes this module's events or counters.
-- Safety: never modifies args, returns SKIP_ORIGINAL, alters a return value, calls a setter or grant, writes a file
-- or does per-frame work. Every body runs under pcall; an error disables the module (hooks pass through).

local reflect = require("pragmata_ap.reflect")
local _gate = nil
do
    local gok, g = pcall(require, "pragmata_ap.reward_gate")
    if gok and type(g) == "table" then _gate = g end
end
local _gate_on = false      -- latched at install: gate module present and its containers flag on

local M = {}

local SCHEMA          = "pragmata.acquisitions/2"
local POSITION_SOURCE = "pre_call_gameobject_transform"
local RING_CAP        = 64      -- retained events (non-draining rolling history)
local RATE_MAX        = 8       -- max recorded events per RATE_WINDOW (sliding)
local RATE_WINDOW     = 1.0     -- seconds
local SCENE_HASH_CAP  = 64      -- max scene hashes copied into the context
local MAX_COORD       = 1e6     -- |coordinate| bound, same as bridge/acquisition_events.py
local UINT32_MAX      = 4294967295
local INT32_MIN, INT32_MAX = -2147483648, 2147483647

-- Build pin: the code pointer of app.DropItemContainerObject.acquireItems on the supported
-- game build, for which the args[2] = this convention and the position chain hold. A
-- different or unreadable pointer means a different build: install nothing.
local PINNED_CONTAINER_CODE_POINTER = 0x1401B6E40

-- Hook targets. `sig` is tried first, then the bare name; whichever resolves must
-- then pass the metadata checks (non-static, exact arity/param types, declaring
-- type) or that target is not hooked.
local TARGETS = {
    {
        kind = "container_acquire",
        type_name = "app.DropItemContainerObject",
        name = "acquireItems",
        sig = "acquireItems()",
        params = {},
        pinned = PINNED_CONTAINER_CODE_POINTER,
    },
    {
        kind = "treasure_drop",
        type_name = "app.TreasureBoxPropDriver",
        name = "onItemDropEvent",
        sig = "onItemDropEvent(via.GameObject)",
        params = { "via.GameObject" },
    },
}

-- Explicit runtime-type allowlist per kind (see header for how to extend).
local ALLOWED_TYPES = {
    container_acquire = {
        "app.DropItemContainerObject",
        "app.PropFilamentContainerObject",     -- Lunafilament pickups (observed)
        "app.DropFilamentContainerObject",     -- enemy filament drops (observed)
        "app.DropActiveSkillContainerObject",  -- active-skill containers
    },
    treasure_drop = {
        "app.TreasureBoxPropDriver",
    },
}

-- Position getter chain (via.Component -> via.GameObject -> via.Transform).
local POS_CHAIN = {
    { type_name = "via.Component",  name = "get_GameObject" },
    { type_name = "via.GameObject", name = "get_Transform" },
    { type_name = "via.Transform",  name = "get_Position" },
}

-- Spawn-id read (best effort; see header). Resolved once at install; a failure
-- leaves spawn_id null for every event and does not affect arming.
local SPAWN_TYPE          = "app.PropSpawnParam"
local SPAWN_ID_FIELD      = "_ID"
local SPAWN_PARENT_DEPTH  = 2       -- ancestors tried after the GameObject itself
local SPAWN_GET_COMPONENT = { type_name = "via.GameObject", sig = "getComponent(System.Type)",
                              name = "getComponent", params = { "System.Type" } }
local SPAWN_GET_PARENT    = { type_name = "via.Transform", sig = "get_Parent()",
                              name = "get_Parent", params = {} }
local GUID_PATTERN = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local ZERO_GUID    = "00000000-0000-0000-0000-000000000000"

-- ---------------------------------------------------------------------------
-- State
-- ---------------------------------------------------------------------------
local _enabled = false
local _state = "off"        -- off | pending | armed | partial | failed | faulted
local _blocker = nil        -- short fixed string when not armed
local _attempted = false    -- one-shot install latch
local _faulted = false
local _armed = {}           -- kind -> true
local _allow = {}           -- kind -> { [type_name] = true }
local _pos_md = {}          -- resolved getter method definitions
local _call_original = nil
local _spawn_md = nil       -- { component = md, parent = md, systype = System.Type } or nil

local _ring = {}
local _count = 0
local _next_aseq = 0        -- aseq the next recorded event receives (0-based)
local _truncated = false    -- sticky: some allowlisted fire was not recorded
local _rate_ts = {}         -- circular RATE_MAX timestamps of recorded events
local _rate_i = 1
local _own_boot_id = nil
local _spawn_reasons = {}     -- reason -> count (null spawn_id causes)
local _spawn_reason_n = 0
local _spawn_read_errors = 0  -- sticky: spawn reads that raised or found no usable _ID

-- Poll-sampled context (primitives only, replaced wholesale each poll).
local _ctx_scene = {}
local _ctx_phase = nil
local _ctx_playable = nil

for kind, list in pairs(ALLOWED_TYPES) do
    _allow[kind] = {}
    for _, tn in ipairs(list) do _allow[kind][tn] = true end
end

local util = require("pragmata_ap.util")
local clock = util.clock

local function fault(where)
    _faulted = true
    _state = "faulted"
    _blocker = where
end

-- ---------------------------------------------------------------------------
-- Opt-in switch (strict boolean; any non-true value is false)
-- ---------------------------------------------------------------------------
function M.set_enabled(on)
    _enabled = (on == true)
    if _enabled and _state == "off" then _state = "pending" end
    return _enabled
end

function M.enabled()
    return _enabled
end

-- ---------------------------------------------------------------------------
-- Install (one-shot; called from the entry point's poll once world_loaded)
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

-- Metadata check: non-static, exact arity + ordered param types, and (unless
-- check_declaring == false) exact declaring type. Unreadable metadata fails closed.
local function method_ok(md, t, check_declaring)
    local ok, good = pcall(function()
        if md:is_static() ~= false then return false end
        if md:get_num_params() ~= #t.params then return false end
        local pts = md:get_param_types()
        for i, want in ipairs(t.params) do
            if full_name(pts and pts[i]) ~= want then return false end
        end
        if check_declaring == false then return true end
        return full_name(md:get_declaring_type()) == t.type_name
    end)
    return ok and good == true
end

-- Best-effort resolution of the spawn-id read path (nil on any failure).
local function resolve_spawn(sdk_)
    local ok, res = pcall(function()
        if type(sdk_.typeof) ~= "function" then return nil end
        local comp = resolve_method(sdk_, SPAWN_GET_COMPONENT.type_name, SPAWN_GET_COMPONENT.sig,
                                    SPAWN_GET_COMPONENT.name)
        local parent = resolve_method(sdk_, SPAWN_GET_PARENT.type_name, SPAWN_GET_PARENT.sig,
                                      SPAWN_GET_PARENT.name)
        if comp == nil or parent == nil then return nil end
        if not method_ok(comp, SPAWN_GET_COMPONENT, false) then return nil end
        if not method_ok(parent, SPAWN_GET_PARENT, false) then return nil end
        local systype = sdk_.typeof(SPAWN_TYPE)
        if systype == nil then return nil end
        return { component = comp, parent = parent, systype = systype }
    end)
    if ok then return res end
    return nil
end

local function pin_ok(sdk_, md, want)
    local ok, addr = pcall(function() return sdk_.to_int64(md:get_function()) end)
    return ok and type(addr) == "number" and addr == want
end

local record, gate_pre   -- forward declarations (defined below)

local function make_pre(sdk_, t)
    local kind = t.kind
    local method = t.type_name .. "." .. t.name
    local gated = (kind == "container_acquire" or kind == "treasure_drop") and _gate_on
    return function(args)
        local rd = gated and {} or nil     -- this fire's reads, handed to the gate below (dropped on return)
        if _enabled and not _faulted then
            local ok = pcall(record, sdk_, kind, method, args, rd)
            if not ok then fault("hook_error") end
        end
        if gated then pcall(gate_pre, sdk_, args, rd, kind) end
        return _call_original
    end
end

local function post_identity(retval)
    return retval
end

-- POST of the gated container hook: closes the gate's window (retval unchanged).
local function make_gate_post()
    return function(retval)
        pcall(_gate.container_post)
        return retval
    end
end

-- deps = { sdk = <sdk> }. Returns M.status(). Installs nothing unless enabled,
-- the build pin matches, and the getter chain resolves; never retries.
function M.try_install(deps)
    if not _enabled then return M.status() end
    if _attempted then return M.status() end
    _attempted = true
    local ok = pcall(function()
        local sdk_ = deps and deps.sdk
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function"
                or type(sdk_.to_managed_object) ~= "function" then
            _state, _blocker = "failed", "sdk_unavailable"
            return
        end
        _call_original = sdk_.PreHookResult and sdk_.PreHookResult.CALL_ORIGINAL

        for i, g in ipairs(POS_CHAIN) do
            local md = resolve_method(sdk_, g.type_name, g.name .. "()", g.name)
            if md == nil then
                _state, _blocker = "failed", "position_getter_unresolved"
                return
            end
            _pos_md[i] = md
        end

        local resolved = {}
        for _, t in ipairs(TARGETS) do
            local md = resolve_method(sdk_, t.type_name, t.sig, t.name)
            if md ~= nil and method_ok(md, t) then resolved[t.kind] = md end
        end
        local cmd = resolved.container_acquire
        if cmd == nil then
            _state, _blocker = "failed", "container_method_unverified"
            return
        end
        if not pin_ok(sdk_, cmd, PINNED_CONTAINER_CODE_POINTER) then
            _state, _blocker = "failed", "build_pin_mismatch"
            return
        end

        _spawn_md = resolve_spawn(sdk_)
        _gate_on = _gate ~= nil and _gate.wants("containers") == true

        local n = 0
        for _, t in ipairs(TARGETS) do
            local md = resolved[t.kind]
            if md ~= nil then
                local post = (t.kind == "container_acquire" and _gate_on) and make_gate_post() or post_identity
                local hok = pcall(sdk_.hook, md, make_pre(sdk_, t), post)
                if hok then _armed[t.kind] = true; n = n + 1 end
            end
        end
        if n == #TARGETS then
            _state, _blocker = "armed", nil
        elseif n > 0 then
            _state, _blocker = "partial", "some_targets_unarmed"
        else
            _state, _blocker = "failed", "hook_failed"
        end
    end)
    if not ok then fault("install_error") end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Hook body (runs inside make_pre's pcall)
-- ---------------------------------------------------------------------------
local function rate_ok(now)
    local oldest = _rate_ts[_rate_i]
    if oldest ~= nil and (now - oldest) < RATE_WINDOW then return false end
    _rate_ts[_rate_i] = now
    _rate_i = (_rate_i % RATE_MAX) + 1
    return true
end

local function finite(v)
    return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

-- Returns (position, gameobject, transform) or nil.
local function read_position(obj)
    local go = _pos_md[1]:call(obj)
    if go == nil then return nil end
    local tr = _pos_md[2]:call(go)
    if tr == nil then return nil end
    local v = _pos_md[3]:call(tr)
    if v == nil then return nil end
    local x, y, z = v.x, v.y, v.z
    if not (finite(x) and finite(y) and finite(z)) then return nil end
    -- Same bound as the bridge parser (bridge/acquisition_events.py MAX_COORD): an
    -- out-of-range coordinate is treated as unreadable instead of poisoning the whole ring
    -- for the strict consumer.
    if math.abs(x) > MAX_COORD or math.abs(y) > MAX_COORD or math.abs(z) > MAX_COORD then return nil end
    return { x, y, z }, go, tr
end

-- Per-failure reason counts (block key spawn_read_reasons). Every null spawn_id
-- records exactly one reason; keys are sanitised and capped so a hostile/odd type
-- name cannot grow the block without bound.
local REASON_MAX_KEYS, REASON_MAX_LEN = 16, 80
local function note_reason(r)
    r = string.gsub(tostring(r), "[^%w%._:%-]", "_")
    if #r > REASON_MAX_LEN then r = string.sub(r, 1, REASON_MAX_LEN) end
    if _spawn_reasons[r] == nil then
        if _spawn_reason_n >= REASON_MAX_KEYS then r = "other" end
        if _spawn_reasons[r] == nil then _spawn_reason_n = _spawn_reason_n + 1 end
    end
    _spawn_reasons[r] = (_spawn_reasons[r] or 0) + 1
end

-- Read-only component lookup: the resolved getComponent method, then (only if that
-- gave nothing) the same getter called by name on the object.
local function spawn_component(go)
    local comp = _spawn_md.component:call(go, _spawn_md.systype)
    if comp ~= nil then return comp end
    local ok, c2 = pcall(function() return go:call("getComponent(System.Type)", _spawn_md.systype) end)
    if ok then return c2 end
    return nil
end

-- PropSpawnParam._ID of `go`. Returns id, found, reason (reason only when not a
-- usable id). found=true means a component was found (id/reason says what it held).
local function spawn_id_on(go)
    local comp = spawn_component(go)
    if comp == nil then return nil, false, "no_component" end
    local tn = full_name(comp:get_type_definition())
    if tn ~= SPAWN_TYPE then return nil, true, "type_mismatch:" .. tostring(tn) end
    local raw = comp:get_field(SPAWN_ID_FIELD)
    if raw == nil then return nil, true, "id_nil" end
    local s = reflect.guid_string(raw)
    if s == nil and type(raw) == "string" then s = raw end   -- already a string-typed _ID
    if type(s) ~= "string" then return nil, true, "id_unreadable" end
    if string.lower(s) == ZERO_GUID then return nil, true, "id_zero" end
    if not string.find(s, GUID_PATTERN) then return nil, true, "id_malformed" end
    return string.lower(s), true
end

-- Best effort: never raises, never faults the module; nil when not found/unreadable.
-- A read that raised, or found the component without a usable id, bumps
-- _spawn_read_errors; every null result also records a reason (note_reason).
-- quiet = true (the reward gate's own read): no counter / reason is touched.
-- Best effort spawn id: getComponent(app.PropSpawnParam) on the GameObject, else on up to SPAWN_PARENT_DEPTH ancestors,
-- then _ID rendered by reflect.guid_string. Which object carries the component is not known in advance, so a null
-- spawn_id can be normal; failures never fault the module (spawn_read_errors counts them).
local function read_spawn_id(go, tr, quiet)
    if _spawn_md == nil or go == nil then return nil end
    local ok, sid, bad, why = pcall(function()
        local g, t = go, tr
        for depth = 0, SPAWN_PARENT_DEPTH do
            local id, found, reason = spawn_id_on(g)
            if found then return id, id == nil, reason end
            if depth == SPAWN_PARENT_DEPTH then return nil, false, "no_spawn_param_depth_limit" end
            if t == nil then return nil, false, "no_transform" end
            t = _spawn_md.parent:call(t)
            if t == nil then return nil, false, "no_spawn_param_no_parent" end
            g = _pos_md[1]:call(t)
            if g == nil then return nil, false, "parent_go_nil" end
        end
        return nil, false, "no_spawn_param_depth_limit"
    end)
    if not ok then
        if quiet then return nil end
        _spawn_read_errors = _spawn_read_errors + 1
        note_reason("error:" .. tostring(sid))
        return nil
    end
    if type(sid) == "string" then return sid end
    if quiet then return nil end
    if bad then _spawn_read_errors = _spawn_read_errors + 1 end
    note_reason(why or "unknown")
    return nil
end

local function commit(ev)
    ev.aseq = _next_aseq
    _next_aseq = _next_aseq + 1
    if _count < RING_CAP then
        _count = _count + 1
        _ring[_count] = ev
    else
        for i = 2, _count do _ring[i - 1] = _ring[i] end
        _ring[_count] = ev
    end
end

-- rd (gated container hook only, else nil): receives this fire's reads for the reward gate.
record = function(sdk_, kind, method, args, rd)
    local obj = sdk_.to_managed_object(args and args[2])
    if obj == nil then return end
    if rd ~= nil then rd.obj = obj end
    local tn = full_name(obj:get_type_definition())
    if tn == nil or not _allow[kind][tn] then return end    -- not allowlisted
    local now = clock()
    -- Read the position before taking a rate slot, so unreadable fires do not
    -- consume the budget of later recordable ones.
    local pos, go, tr = read_position(obj)
    if rd ~= nil then rd.pos, rd.go, rd.tr, rd.pos_read = pos, go, tr, true end
    if pos == nil then _truncated = true; return end         -- unrecordable fire
    if not rate_ok(now) then _truncated = true; return end
    local spawn_id = read_spawn_id(go, tr)                   -- best effort, may be nil
    if rd ~= nil then rd.spawn_id, rd.spawn_read = spawn_id, true end
    commit({
        aseq = nil,
        kind = kind,
        method = method,
        game_timestamp = math.floor(now * 1000),
        position = pos,
        position_source = POSITION_SOURCE,
        phase = _ctx_phase,
        is_playable = _ctx_playable,
        scene_hashes = _ctx_scene,     -- immutable per-poll copy, safe to share
        object_type = tn,
        -- items: always null; the schema requires both an item id and a count, and no count
        -- source is read.
        items = nil,
        spawn_id = spawn_id,
        __order = { "aseq", "kind", "method", "game_timestamp", "position",
                    "position_source", "phase", "is_playable", "scene_hashes",
                    "object_type", "items", "spawn_id" },
    })
end

-- Gated container PRE: completes what record() did not read (any runtime type, rate-limited
-- or disabled fires) and hands spawn id, position and the object to the gate. Runs inside
-- the PRE only.
gate_pre = function(sdk_, args, rd, kind)
    rd = rd or {}
    local obj = rd.obj
    if obj == nil then obj = sdk_.to_managed_object(args and args[2]) end
    if obj == nil then return end
    if not rd.pos_read and _pos_md[3] ~= nil then
        local ok, pos, go, tr = pcall(read_position, obj)
        if ok then rd.pos, rd.go, rd.tr = pos, go, tr end
    end
    if kind == "treasure_drop" then                  -- box: keyed by exact scene position, plus the driver and its
        local ok, tn = pcall(full_name, obj:get_type_definition())   -- onItemDropEvent GameObject argument
        if ok and tn ~= nil and _allow.treasure_drop[tn] then
            local gok, go = pcall(sdk_.to_managed_object, args and args[3])
            _gate.box_pre(rd.pos, obj, gok and go or nil)
        end
        return
    end
    local spawn_id = rd.spawn_id
    if not rd.spawn_read then
        local go = rd.go
        if go == nil and _pos_md[1] ~= nil then
            local ok, g = pcall(function() return _pos_md[1]:call(obj) end)
            if ok then go = g end
        end
        spawn_id = read_spawn_id(go, rd.tr, true)
    end
    _gate.container_pre(obj, spawn_id, rd.pos)
end

-- ---------------------------------------------------------------------------
-- Poll-side API (called from observer.build_snapshot at <= 2 Hz)
-- ---------------------------------------------------------------------------

-- ctx = { scene_hashes = <observer scene.current_hashes list|nil>,
--         game_mode = <observer game_mode section|nil> }. Copies primitives only.
-- An unknown / partial / out-of-range hash list becomes [] (= not known).
function M.sample_context(ctx)
    local ok = pcall(function()
        local scene = {}
        local src = ctx and ctx.scene_hashes
        if type(src) == "table" and not src.incomplete and not src.truncated
                and #src <= SCENE_HASH_CAP then
            local seen = {}
            for i = 1, #src do
                local h = src[i]
                if type(h) ~= "number" or h ~= math.floor(h) or h < 0 or h > UINT32_MAX then
                    scene = {}
                    break
                end
                if not seen[h] then              -- the bridge parser rejects duplicates
                    seen[h] = true
                    scene[#scene + 1] = h
                end
            end
        end
        local gm = ctx and ctx.game_mode
        local phase, playable = nil, nil
        if type(gm) == "table" then
            local p = gm.current_phase
            if type(p) == "number" and p == math.floor(p) and p >= INT32_MIN and p <= INT32_MAX then
                phase = p
            end
            if type(gm.is_playable) == "boolean" then playable = gm.is_playable end
        end
        _ctx_scene, _ctx_phase, _ctx_playable = scene, phase, playable
    end)
    if not ok then fault("context_error") end
end

local BLOCK_ORDER = { "schema", "enabled", "known", "truncated", "boot_id",
                      "next_aseq", "spawn_id_ready", "spawn_read_errors", "spawn_read_reasons", "events" }

local function reasons_block()
    local keys = {}
    for k in pairs(_spawn_reasons) do keys[#keys + 1] = k end
    table.sort(keys)
    local o = { __order = keys }
    for _, k in ipairs(keys) do o[k] = _spawn_reasons[k] end
    return o
end

local function disabled_block(boot_id)
    return {
        schema = SCHEMA, enabled = false, known = false, truncated = false,
        boot_id = boot_id, next_aseq = 0, spawn_id_ready = false, spawn_read_errors = 0,
        spawn_read_reasons = reasons_block(),
        events = {},
        __order = BLOCK_ORDER,
    }
end

-- The `acquisitions` block. boot_id should be the observer snapshot's boot_id so
-- aseq is scoped to the same boot the consumer already tracks.
function M.block(boot_id)
    if type(boot_id) ~= "string" then
        if _own_boot_id == nil then
            _own_boot_id = string.format("acq-%d", math.floor(clock() * 1000))
        end
        boot_id = _own_boot_id
    end
    if not _enabled then return disabled_block(boot_id) end
    local ok, b = pcall(function()
        local events = {}
        for i = 1, _count do events[i] = _ring[i] end
        return {
            schema = SCHEMA,
            enabled = true,
            -- "partial" (some targets armed) still records valid events from the
            -- armed hook(s); reporting known=false would make the bridge ignore them.
            known = (_state == "armed" or _state == "partial") and not _faulted,
            truncated = _truncated,
            boot_id = boot_id,
            next_aseq = _next_aseq,
            spawn_id_ready = (_spawn_md ~= nil),
            spawn_read_errors = _spawn_read_errors,
            spawn_read_reasons = reasons_block(),
            events = events,
            __order = BLOCK_ORDER,
        }
    end)
    if ok then return b end
    fault("block_error")
    local d = disabled_block(boot_id)
    d.enabled = true
    return d
end

-- Primitive status for the panel / tests.
function M.status()
    local kinds = {}
    for _, t in ipairs(TARGETS) do
        if _armed[t.kind] then kinds[#kinds + 1] = t.kind end
    end
    return {
        enabled = _enabled, state = _state, blocker = _blocker,
        armed_kinds = kinds, faulted = _faulted, retained = _count,
        next_aseq = _next_aseq, truncated = _truncated,
        spawn_id_ready = (_spawn_md ~= nil), spawn_read_errors = _spawn_read_errors,
    }
end

M._internals = {
    SCHEMA = SCHEMA, RING_CAP = RING_CAP, RATE_MAX = RATE_MAX,
    SPAWN_PARENT_DEPTH = SPAWN_PARENT_DEPTH,
    RATE_WINDOW = RATE_WINDOW, ALLOWED_TYPES = ALLOWED_TYPES, TARGETS = TARGETS,
    PINNED_CONTAINER_CODE_POINTER = PINNED_CONTAINER_CODE_POINTER,
}

return M
