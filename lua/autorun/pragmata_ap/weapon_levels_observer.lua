--
-- pragmata_ap.weapon_levels_observer -- optional, read-only reader for the observer's
-- `weapon_levels` section: weapon_id -> `_Level` (and `_Unlock`) of every
-- record of the main-game weapon purchase table, so a weapon-level purchase can be
-- observed as a level increase.
--
-- Require-only: loading performs no SDK call, IO, hook or callback. observer.lua calls
-- M.read() only while its weapon_levels switch is enabled (default off).
--
-- Read path (field-only):
--   app.WeaponManager._PurchaseWeaponMainGame : app.WeaponManager.PurchaseWeaponTable
--   its unique List<app.PurchaseWeaponInfo> field -> _items[i]._ID / _Level / _Unlock
-- Exact owner/type/static/literal metadata is validated before any value read; receiver type
-- checked on every get_data. No getters, no method calls, no setters, no hooks. The
-- table is bounded (CAP 128; about 70 interop calls per read for 17 records).
--
-- Throttle: one real read per READ_INTERVAL seconds, last block re-emitted in between.
--
-- Output:
--   { schema = "pragmata.weapon_levels/1", known, read_sequence, reads, error_count,
--     weapons_total = int|nil,
--     weapons = { { weapon_id = uint32, level = int32, unlocked = bool }, ... } }
-- known=false => read failed (weapons empty): unknown, never "no weapons".
-- Raw evidence only; the 0-vs-1 level offset is not asserted.

local M = {}

M.SCHEMA = "pragmata.weapon_levels/1"
M.READ_INTERVAL = 1.0
M.CAP = 128
local MANAGER = "app.WeaponManager"
local TABLE = "app.WeaponManager.PurchaseWeaponTable"
local INFO = "app.PurchaseWeaponInfo"
local LIST = "System.Collections.Generic.List`1<app.PurchaseWeaponInfo>"
local ARRAY = INFO .. "[]"
local MANAGER_FIELD = "_PurchaseWeaponMainGame"
local I32, U32 = 2147483647, 4294967295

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
    if name(td) ~= owner then error("owner mismatch: " .. owner) end
    local f = td:get_field(n)
    if f == nil or f:get_name() ~= n or name(f:get_declaring_type()) ~= owner
        or name(f:get_type()) ~= t or f:is_static() ~= false or f:is_literal() ~= false then
        error("field metadata mismatch: " .. owner .. "." .. n)
    end
    return f
end
local function read(f, o, t) receiver(o, t); return f:get_data(o) end

local function list_field(sdk)
    local td = sdk.find_type_definition(TABLE)
    if name(td) ~= TABLE then error("table type mismatch") end
    local fields = td:get_fields()
    if type(fields) ~= "table" and type(fields) ~= "userdata" then error("fields unavailable") end
    local found
    for i, f in ipairs(fields) do
        if i > 32 then error("table metadata truncated") end
        local static, literal = f:is_static(), f:is_literal()
        if type(static) ~= "boolean" or type(literal) ~= "boolean" then error("unknown field flags") end
        if name(f:get_declaring_type()) == TABLE and name(f:get_type()) == LIST
            and not static and not literal then
            if found then error("ambiguous purchase list") end
            found = f
        end
    end
    if not found then error("purchase list field unavailable") end
    return found
end

local seq_or_nil = util.seq_or_nil

local _stats = { reads = 0, errors = 0, last_error = nil }
local _cache = nil   -- { block = table, at = number|nil }

function M.reset()
    _stats = { reads = 0, errors = 0, last_error = nil }
    _cache = nil
end

function M.stats()
    return { reads = _stats.reads, errors = _stats.errors, last_error = _stats.last_error }
end

local BLOCK_ORDER = { "schema", "known", "read_sequence", "reads", "error_count",
    "weapons_total", "weapons" }
local ROW_ORDER = { "weapon_id", "level", "unlocked" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, read_sequence = seq_or_nil(read_sequence),
        reads = _stats.reads, error_count = _stats.errors, weapons_total = nil,
        weapons = {}, __order = BLOCK_ORDER }
end

function M.unknown_block(read_sequence) return new_block(read_sequence) end

local function due(now)
    if _cache == nil then return true end
    if type(now) ~= "number" or now ~= now then return true end
    local at = _cache.at
    return at == nil or now < at or now - at >= M.READ_INTERVAL
end

local function do_read(sdk, block)
    local tablef = field(sdk, MANAGER, MANAGER_FIELD, TABLE)
    local listf = list_field(sdk)
    local sizef = field(sdk, LIST, "_size", "System.Int32")
    local versionf = field(sdk, LIST, "_version", "System.Int32")
    local itemsf = field(sdk, LIST, "_items", ARRAY)
    local idf = field(sdk, INFO, "_ID", "System.UInt32")
    local levelf = field(sdk, INFO, "_Level", "System.Int32")
    local unlockf = field(sdk, INFO, "_Unlock", "System.Boolean")
    local manager = sdk.get_managed_singleton(MANAGER)
    local holder = read(tablef, manager, MANAGER)
    local list = read(listf, holder, TABLE)
    local size = integer(read(sizef, list, LIST), 0, M.CAP)
    local version = integer(read(versionf, list, LIST), 0, I32)
    local items = read(itemsf, list, LIST)
    if size > 0 or items ~= nil then
        receiver(items, ARRAY)
        if integer(items:get_size(), 0, I32) < size then error("capacity mismatch") end
    end
    local rows, seen = {}, {}
    for i = 0, size - 1 do
        local unit = items:get_element(i)
        local id = integer(read(idf, unit, INFO), 0, U32)
        local unlocked = read(unlockf, unit, INFO)
        if type(unlocked) ~= "boolean" then error("unknown unlock flag") end
        if seen[id] then error("duplicate weapon id") end
        seen[id] = true
        rows[#rows + 1] = { weapon_id = id, level = integer(read(levelf, unit, INFO), -I32 - 1, I32),
            unlocked = unlocked, __order = ROW_ORDER }
    end
    if read(tablef, manager, MANAGER) ~= holder or read(listf, holder, TABLE) ~= list
        or read(itemsf, list, LIST) ~= items or read(sizef, list, LIST) ~= size
        or read(versionf, list, LIST) ~= version then error("purchase table changed") end
    block.known = true
    block.weapons = rows
    block.weapons_total = #rows
end

-- One (throttled) read. `read_sequence`: observer sequence of THIS poll (stamped only on
-- a real read). `now`: caller clock in seconds.
function M.read(sdk, read_sequence, now)
    if not due(now) then return _cache.block end
    _stats.reads = _stats.reads + 1
    local block = new_block(read_sequence)
    local ok, err = pcall(do_read, sdk, block)
    if not ok then
        _stats.errors = _stats.errors + 1
        _stats.last_error = string.sub(tostring(err), 1, 256)
        block = new_block(read_sequence)
    end
    block.reads, block.error_count = _stats.reads, _stats.errors
    _cache = { block = block, at = (type(now) == "number" and now == now) and now or nil }
    return block
end

return M
