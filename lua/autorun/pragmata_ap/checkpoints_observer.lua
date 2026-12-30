-- pragmata_ap.checkpoints_observer: read-only reader for the observer's `checkpoints` section:
-- the ids of the released checkpoints (escape-hatch activation corresponds to a release).
--
-- Loading performs no SDK call, IO, hook or callback. observer.lua calls M.read() only while
-- its checkpoints switch is enabled (default off).
--
-- Read path (fields only, no method calls such as isContaineReleasedList/getReleasedHash):
--   app.CheckPointManager._ReleasedCheckPointList : List<app.CheckPointInfo>
--   -> _size/_version/_items (app.CheckPointInfo[]) -> element._CheckPointHash (UInt32).
-- The declared field type may be IList<CheckPointInfo> or List<CheckPointInfo>; the receiver
-- must be exactly List<CheckPointInfo>. Owner/type/static/literal metadata is validated
-- before any value read, and the receiver type is checked on every get_data. A list that
-- changes during the read (field, _items, _size or _version) drops the block (known=false).
-- Bounded: at most MAX_IDS (512) entries. `last_error` (<=256 chars) names the failure.
--
-- Throttle: one real read per READ_INTERVAL seconds; the last block is re-emitted in between.
--
-- Output:
--   { schema = "pragmata.checkpoints/1", known, version = int|nil (List _version),
--     read_sequence, reads, error_count, released_total = int|nil,
--     released = { uint32, ... } (ascending, distinct), last_access_id = nil,
--     last_error = string|nil (<=256 chars; most recent failed read, kept across reads) }
-- last_access_id is always null (no verified id field). known=false means the read failed:
-- the state is unknown, not "nothing released".

local M = {}

M.SCHEMA = "pragmata.checkpoints/1"
M.READ_INTERVAL = 1.0
M.MAX_IDS = 512
local MANAGER = "app.CheckPointManager"
local INFO = "app.CheckPointInfo"
local FIELD = "_ReleasedCheckPointList"
local LIST = "System.Collections.Generic.List`1<app.CheckPointInfo>"
local ILIST = "System.Collections.Generic.IList`1<app.CheckPointInfo>"
local ARRAY = INFO .. "[]"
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
local function field(sdk, owner, n, t, alt)
    local td = sdk.find_type_definition(owner)
    if name(td) ~= owner then error("owner mismatch: " .. owner) end
    local f = td:get_field(n)
    if f == nil or f:get_name() ~= n or name(f:get_declaring_type()) ~= owner
        or (name(f:get_type()) ~= t and name(f:get_type()) ~= alt)
        or f:is_static() ~= false or f:is_literal() ~= false then
        error("field metadata mismatch: " .. owner .. "." .. n)
    end
    return f
end
local function read(f, o, t) receiver(o, t); return f:get_data(o) end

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

local BLOCK_ORDER = { "schema", "known", "version", "read_sequence", "reads", "error_count",
    "released_total", "released", "last_access_id", "last_error" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, version = nil, read_sequence = seq_or_nil(read_sequence),
        reads = _stats.reads, error_count = _stats.errors, released_total = nil, released = {},
        last_access_id = nil, last_error = _stats.last_error, __order = BLOCK_ORDER }
end

function M.unknown_block(read_sequence) return new_block(read_sequence) end

local function due(now)
    if _cache == nil then return true end
    if type(now) ~= "number" or now ~= now then return true end
    local at = _cache.at
    return at == nil or now < at or now - at >= M.READ_INTERVAL
end

local function do_read(sdk, block)
    local listf = field(sdk, MANAGER, FIELD, LIST, ILIST)
    local sizef = field(sdk, LIST, "_size", "System.Int32")
    local versionf = field(sdk, LIST, "_version", "System.Int32")
    local itemsf = field(sdk, LIST, "_items", ARRAY)
    local hashf = field(sdk, INFO, "_CheckPointHash", "System.UInt32")
    local manager = sdk.get_managed_singleton(MANAGER)
    local list = read(listf, manager, MANAGER)
    if list == nil then error("released list absent") end
    local size = integer(read(sizef, list, LIST), 0, M.MAX_IDS)
    local version = integer(read(versionf, list, LIST), 0, I32)
    local items = read(itemsf, list, LIST)
    if size > 0 or items ~= nil then
        receiver(items, ARRAY)
        if integer(items:get_size(), 0, I32) < size then error("list capacity mismatch") end
    end
    local ids = {}
    for i = 0, size - 1 do
        ids[#ids + 1] = integer(read(hashf, items:get_element(i), INFO), 0, U32)
    end
    if read(listf, manager, MANAGER) ~= list or read(itemsf, list, LIST) ~= items
        or read(sizef, list, LIST) ~= size or read(versionf, list, LIST) ~= version then
        error("released list changed during read")
    end
    table.sort(ids)
    local out = {}
    for _, id in ipairs(ids) do
        if out[#out] ~= id then out[#out + 1] = id end
    end
    block.known = true
    block.version = version
    block.released = out
    block.released_total = #out
end

-- One throttled read. `read_sequence` is the observer sequence of this poll (stamped only on
-- a real read); `now` is the caller clock in seconds.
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
    block.reads, block.error_count, block.last_error = _stats.reads, _stats.errors, _stats.last_error
    _cache = { block = block, at = (type(now) == "number" and now == now) and now or nil }
    return block
end

return M
