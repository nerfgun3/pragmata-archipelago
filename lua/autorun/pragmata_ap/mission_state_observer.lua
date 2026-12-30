-- pragmata_ap.mission_state_observer: read-only reader for the observer's `mission_state`
-- section (per-mission clear counters, e.g. Training Simulations).
--
-- Loading performs no SDK call, IO, hook or callback. observer.lua calls M.read() only while
-- its mission_state switch is enabled.
--
-- Read path (fields only):
--   app.DatabaseManager.<savedata>k__BackingField : app.DatabaseManager.SaveData
--   SaveData.Units : List<app.DatabaseManager.Unit>  (Unit: Hash, KindHash, MissionData)
--   Unit.MissionData : app.DatabaseManager.Unit.MissionDataUnit
--     TotalClear / TotalClearAtCleared (required); TotalFail / TotalFailAtCleared /
--     RecordTime / RecordScore (optional: absent metadata gives nil, never an error).
-- Owner/type/static/literal metadata is validated before any value read, and the receiver
-- type is checked on every get_data. No getters, no method calls, no setters, no hooks.
-- Only units whose MissionData child is non-nil are emitted (<= MAX_MISSIONS); the unit list
-- is scanned up to MAX_UNITS entries. The set of mission-unit indices is cached while the
-- list object, its _version and _size are unchanged (otherwise the whole list is rescanned),
-- so steady state reads only about 50 units per second.
--
-- Throttle: one real read per READ_INTERVAL seconds; the last block is re-emitted in between
-- with its own read_sequence (same contract as chapter_state_observer.lua).
--
-- Output:
--   { schema = "pragmata.mission_state/1", known, version = int|nil, incomplete, truncated,
--     read_sequence, reads, error_count, missions_total = int|nil, digest = "8hex"|nil,
--     missions = { { mission_id = uint32 (Unit.Hash), kind_hash = uint32,
--                    total_clear, clear_at_cleared, total_fail|nil, fail_at_cleared|nil,
--                    record_time_ms|nil, record_score_milli|nil } } }
-- known=false means the read failed (missions empty): the state is unknown, not "no
-- missions".
-- digest: h = (h*31 + byte) % 2^32 over the decimal "mission_id\n" strings in order, so a
-- mission-set change is detectable. record_* are floor(x*1000+0.5) of the raw float, nil when
-- not finite, negative or huge. Raw values only; clear semantics are not interpreted.

local M = {}

M.SCHEMA = "pragmata.mission_state/1"
M.READ_INTERVAL = 1.0
M.MAX_MISSIONS = 128
M.MAX_UNITS = 4096
local MANAGER = "app.DatabaseManager"
local SAVE = "app.DatabaseManager.SaveData"
local UNIT = "app.DatabaseManager.Unit"
local MISSION = UNIT .. ".MissionDataUnit"
local LIST = "System.Collections.Generic.List`1<app.DatabaseManager.Unit>"
local U32, I32 = 4294967295, 2147483647
local MOD = 4294967296

local util = require("pragmata_ap.util")
local name = util.type_name
local receiver = util.receiver
local function integer(v, min, max)
    if type(v) ~= "number" or v ~= v or v < min or v > max or v ~= math.floor(v) then
        error("invalid integer")
    end
    return v
end
local function field(sdk, owner, n, t)
    local td = sdk.find_type_definition(owner)
    if name(td) ~= owner then error("type mismatch: " .. owner) end
    local f = td:get_field(n)
    if f == nil or f:get_name() ~= n or name(f:get_declaring_type()) ~= owner
        or name(f:get_type()) ~= t or f:is_static() ~= false or f:is_literal() ~= false then
        error("field metadata mismatch: " .. owner .. "." .. n)
    end
    return f
end
local function optional_field(sdk, owner, n, t)
    local f = sdk.find_type_definition(owner):get_field(n)
    if f == nil then return nil end                 -- absent: nil column, not an error
    return field(sdk, owner, n, t)                  -- present: must match exactly
end
local function read(f, o, t) receiver(o, t); return f:get_data(o) end

local function hash_step(h, s)
    for i = 1, #s do h = (h * 31 + s:byte(i)) % MOD end
    return h
end

local seq_or_nil = util.seq_or_nil

local function milli(v)
    if type(v) ~= "number" or v ~= v or v < 0 or v > 1e9 then return nil end
    return math.floor(v * 1000 + 0.5)
end

local _stats = { reads = 0, errors = 0, last_error = nil }
local _cache = nil       -- { block = table, at = number|nil }
local _index = nil       -- { list, version, size, idx = { i, ... }, incomplete }

function M.reset()
    _stats = { reads = 0, errors = 0, last_error = nil }
    _cache = nil
    _index = nil
end

function M.stats()
    return { reads = _stats.reads, errors = _stats.errors, last_error = _stats.last_error }
end

local BLOCK_ORDER = { "schema", "known", "version", "incomplete", "truncated", "read_sequence",
    "reads", "error_count", "missions_total", "digest", "missions" }
local MISSION_ORDER = { "mission_id", "kind_hash", "total_clear", "clear_at_cleared", "total_fail",
    "fail_at_cleared", "record_time_ms", "record_score_milli" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, version = nil, incomplete = true, truncated = false,
        read_sequence = seq_or_nil(read_sequence), reads = _stats.reads, error_count = _stats.errors,
        missions_total = nil, digest = nil, missions = {}, __order = BLOCK_ORDER }
end

-- Block with nothing known (no engine access).
function M.unknown_block(read_sequence)
    return new_block(read_sequence)
end

local function due(now)
    if _cache == nil then return true end
    if type(now) ~= "number" or now ~= now then return true end
    local at = _cache.at
    return at == nil or now < at or now - at >= M.READ_INTERVAL
end

local function do_read(sdk, block)
    local savef = field(sdk, MANAGER, "<savedata>k__BackingField", SAVE)
    local unitsf = field(sdk, SAVE, "Units", LIST)
    local hashf = field(sdk, UNIT, "Hash", "System.UInt32")
    local kindf = field(sdk, UNIT, "KindHash", "System.UInt32")
    local missionf = field(sdk, UNIT, "MissionData", MISSION)
    local clearf = field(sdk, MISSION, "TotalClear", "System.Int32")
    local clearcf = field(sdk, MISSION, "TotalClearAtCleared", "System.Int32")
    local failf = optional_field(sdk, MISSION, "TotalFail", "System.Int32")
    local failcf = optional_field(sdk, MISSION, "TotalFailAtCleared", "System.Int32")
    local timef = optional_field(sdk, MISSION, "RecordTime", "System.Single")
    local scoref = optional_field(sdk, MISSION, "RecordScore", "System.Single")
    local sizef = field(sdk, LIST, "_size", "System.Int32")
    local versionf = field(sdk, LIST, "_version", "System.Int32")
    local lf = sdk.find_type_definition(LIST):get_field("_items")
    if lf == nil then error("list items metadata missing") end
    local array_type = name(lf:get_type())
    if array_type ~= "app.DatabaseManager.Unit[]" then error("unexpected items array: " .. array_type) end
    local itemsf = field(sdk, LIST, "_items", array_type)

    local manager = sdk.get_managed_singleton(MANAGER)
    receiver(manager, MANAGER)
    local save = read(savef, manager, MANAGER)
    local list = read(unitsf, save, SAVE)
    local size = integer(read(sizef, list, LIST), 0, I32)
    local version = integer(read(versionf, list, LIST), 0, I32)
    local items = read(itemsf, list, LIST)
    receiver(items, array_type)
    if integer(items:get_size(), 0, I32) < size then error("list capacity mismatch") end
    local scan = math.min(size, M.MAX_UNITS)
    local truncated = size > M.MAX_UNITS

    local idx
    if _index ~= nil and _index.list == list and _index.version == version and _index.size == size then
        idx = _index.idx
    else
        idx = {}
        for i = 0, scan - 1 do
            local unit = items:get_element(i)
            receiver(unit, UNIT)
            if read(missionf, unit, UNIT) ~= nil then
                if #idx >= M.MAX_MISSIONS then truncated = true; break end
                idx[#idx + 1] = i
            end
        end
        _index = { list = list, version = version, size = size, idx = idx }
    end

    local missions, seen, global = {}, {}, 0
    for _, i in ipairs(idx) do
        local unit = items:get_element(i)
        receiver(unit, UNIT)
        local id = integer(read(hashf, unit, UNIT), 0, U32)
        local kind = integer(read(kindf, unit, UNIT), 0, U32)
        if seen[id] then error("duplicate mission id") end
        seen[id] = true
        local m = read(missionf, unit, UNIT)
        if m == nil then error("mission child vanished") end   -- cached index stale
        local row = { mission_id = id, kind_hash = kind,
            total_clear = integer(read(clearf, m, MISSION), 0, I32),
            clear_at_cleared = integer(read(clearcf, m, MISSION), 0, I32),
            __order = MISSION_ORDER }
        if failf then row.total_fail = integer(read(failf, m, MISSION), 0, I32) end
        if failcf then row.fail_at_cleared = integer(read(failcf, m, MISSION), 0, I32) end
        if timef then row.record_time_ms = milli(read(timef, m, MISSION)) end
        if scoref then row.record_score_milli = milli(read(scoref, m, MISSION)) end
        global = hash_step(global, tostring(id) .. "\n")
        missions[#missions + 1] = row
    end
    if read(savef, manager, MANAGER) ~= save or read(unitsf, save, SAVE) ~= list
        or read(itemsf, list, LIST) ~= items or read(sizef, list, LIST) ~= size
        or read(versionf, list, LIST) ~= version then
        _index = nil
        error("unit list changed during read")
    end
    block.known = true
    block.version = version
    block.missions = missions
    block.missions_total = #missions
    block.digest = string.format("%08x", global)
    block.truncated = truncated
    block.incomplete = truncated
end

-- One throttled read. `read_sequence` is the observer sequence of this poll (stamped only on
-- a real read); `now` is the caller clock in seconds (spaces reads by READ_INTERVAL).
function M.read(sdk, read_sequence, now)
    if not due(now) then return _cache.block end
    _stats.reads = _stats.reads + 1
    local block = new_block(read_sequence)
    local ok, err = pcall(do_read, sdk, block)
    if not ok then
        _stats.errors = _stats.errors + 1
        _stats.last_error = string.sub(tostring(err), 1, 256)
        _index = nil
        block = new_block(read_sequence)
    end
    block.reads, block.error_count = _stats.reads, _stats.errors
    _cache = { block = block, at = (type(now) == "number" and now == now) and now or nil }
    return block
end

return M
