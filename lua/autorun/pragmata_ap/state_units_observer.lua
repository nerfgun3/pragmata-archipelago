--
-- pragmata_ap.state_units_observer -- optional, read-only reader for the observer's `state_units` section.
--
-- Require-only: loading this module performs no SDK call, IO, hook or callback.
-- observer.lua calls M.read() only while its state_units switch is enabled.
--
-- Read path is field-only: exact owner/type/static/literal field metadata is validated before any value read;
-- the receiver type is checked on every get_data. No getters, no method calls, no setters: the only engine
-- surface is find_type_definition / get_managed_singleton, field metadata, get_data, and the managed array's
-- get_size / get_element.
--
-- Cost: a full Units scan (Hash only, bounded by CAP) happens only when the Units list `_version` or `_size`
-- differs from the cached one, or when some watched hash has no cached index and at least
-- ABSENT_RESCAN_SECONDS passed since the last full scan (caller clock `now`; a backwards clock also counts as
-- due). Otherwise only the watched hashes are read, at their cached indices, re-checking `Hash` at each index;
-- a moved hash forces one rescan in the same read. Only primitives are cached; no instance handle is kept
-- across reads.
--
-- Output: { schema = "pragmata.state_units/2", known = bool, version = int|nil,
--           read_sequence = int|nil,
--           units = { { hash = uint32, bits = uint32|nil }, ... } }  (sorted by hash)
-- read_sequence is the observer snapshot sequence of this read (caller supplied; a
-- non-positive-integer value is emitted as null, which the bridge rejects).
-- known=false => version and every bits are nil (unknown, never 0). bits=nil with
-- known=true => the watched hash is not a unit in this list. Raw bits are evidence
-- only; nothing here decides or authorizes an AP check.

local M = {}

M.SCHEMA = "pragmata.state_units/2"
local MANAGER = "app.StateManager"
local SAVE = MANAGER .. ".SaveData"
local UNIT = MANAGER .. ".Unit"
local LIST = "System.Collections.Generic.List`1<app.StateManager.Unit>"
local ARRAY = UNIT .. "[]"
local CAP = 4096  -- full-scan unit cap
-- watch-list cap: per poll at most 512 cached-index element reads + 1 Hash and 1 StateBits get_data each;
-- full Units scans stay bounded by CAP
local MAX_WATCH = 512
local MAX_MANAGER_FIELDS = 64
local ABSENT_RESCAN_SECONDS = 10 -- min spacing of absent-hash rescans
local U32 = 4294967295
local I32 = 2147483647
M.MAX_UNITS = CAP
M.MAX_WATCH = MAX_WATCH
M.ABSENT_RESCAN_SECONDS = ABSENT_RESCAN_SECONDS

local util = require("pragmata_ap.util")
local name = util.type_name
local function receiver(obj, owner)
    if obj == nil or name(obj:get_type_definition()) ~= owner then error("receiver mismatch: " .. owner) end
end
local function uint(value, maximum)
    if type(value) ~= "number" or value ~= value or value < 0 or value > maximum
        or value ~= math.floor(value) then error("invalid integer") end
    return value
end
local function exact(sdk, owner, field_name, value_type)
    local td = sdk.find_type_definition(owner)
    if name(td) ~= owner then error("owner mismatch: " .. owner) end
    local f = td:get_field(field_name)
    if f == nil or f:get_name() ~= field_name or name(f:get_declaring_type()) ~= owner
        or name(f:get_type()) ~= value_type or f:is_static() ~= false
        or f:is_literal() ~= false then error("field metadata mismatch: " .. owner .. "." .. field_name) end
    return f
end
local function read(f, obj, owner) receiver(obj, owner); return f:get_data(obj) end

-- Exactly one own, instance, nonliteral manager field of the SaveData type (the
-- native field name is not assumed). Ambiguity/truncation refuses before values.
local function unique_savedata(sdk)
    local td = sdk.find_type_definition(MANAGER)
    if name(td) ~= MANAGER then error("manager type mismatch") end
    local fields = td:get_fields()
    if type(fields) ~= "table" and type(fields) ~= "userdata" then error("field list unavailable") end
    local selected
    for i, f in ipairs(fields) do
        if i > MAX_MANAGER_FIELDS then error("manager field metadata truncated") end
        local owner, value_type = name(f:get_declaring_type()), name(f:get_type())
        local static, literal = f:is_static(), f:is_literal()
        if type(static) ~= "boolean" or type(literal) ~= "boolean" then error("unknown field flags") end
        if owner == MANAGER and value_type == SAVE and not static and not literal then
            if selected then error("ambiguous SaveData fields") end
            selected = f
        end
    end
    if selected == nil then error("no unique instance SaveData field") end
    return selected
end

-- Validated field descriptors (type metadata only; sticky once fully validated).
local _meta = nil
local function metadata(sdk)
    if _meta ~= nil then return _meta end
    local m = {
        savedata = unique_savedata(sdk),
        units = exact(sdk, SAVE, "Units", LIST),
        hash = exact(sdk, UNIT, "Hash", "System.UInt32"),
        bits = exact(sdk, UNIT, "StateBits", "System.UInt32"),
        size = exact(sdk, LIST, "_size", "System.Int32"),
        version = exact(sdk, LIST, "_version", "System.Int32"),
        items = exact(sdk, LIST, "_items", ARRAY),
    }
    _meta = m
    return m
end

-- Index cache: primitives only. { version = int, size = int, index = {[hash] = i},
-- absent = bool (some watched hash had no index), scanned_at = number|nil }
local _cache = nil
local _stats = { reads = 0, full_scans = 0, unknown = 0, last_error = nil }

-- Drop every cache (metadata + index). Called when the watch list changes.
function M.reset()
    _meta = nil
    _cache = nil
    _stats = { reads = 0, full_scans = 0, unknown = 0, last_error = nil }
end

function M.stats()
    return { reads = _stats.reads, full_scans = _stats.full_scans,
             unknown = _stats.unknown, last_error = _stats.last_error }
end

-- Validate a caller watch list: a plain sequence of <= MAX_WATCH distinct uint32
-- integers. Returns a new sorted array, or nil + reason (fail closed: the caller
-- watches nothing rather than a partially valid list).
function M.normalize_watch(list)
    if type(list) ~= "table" then return nil, "watch list must be a table" end
    local n = #list
    local count = 0
    for _ in pairs(list) do count = count + 1 end
    if count ~= n then return nil, "watch list must be a plain sequence" end
    if n > MAX_WATCH then return nil, "watch list exceeds cap" end
    local out, seen = {}, {}
    for i = 1, n do
        local h = list[i]
        if type(h) ~= "number" or h ~= h or h < 0 or h > U32 or h ~= math.floor(h) then
            return nil, "watch entry is not a uint32"
        end
        if seen[h] then return nil, "duplicate watch entry" end
        seen[h] = true
        out[#out + 1] = h
    end
    table.sort(out)
    return out
end

-- The caller's read sequence if it is an integer in [1, 2^53-1], else nil (-> JSON
-- null, which the bridge parser rejects: fail closed).
local seq_or_nil = util.seq_or_nil

local function new_block(known, version, read_sequence)
    return { schema = M.SCHEMA, known = known, version = version,
        read_sequence = seq_or_nil(read_sequence), units = {},
        __order = { "schema", "known", "version", "read_sequence", "units" } }
end

-- Block with every watched hash unknown (no engine access).
function M.unknown_block(watch, read_sequence)
    local block = new_block(false, nil, read_sequence)
    for _, h in ipairs(watch or {}) do
        block.units[#block.units + 1] = { hash = h, bits = nil, __order = { "hash", "bits" } }
    end
    return block
end

-- Full scan: Hash of every unit (bounded by size <= CAP), duplicate hash refuses.
-- Returns a fresh cache record.
local function scan(D, array, size, ver, watch, now)
    local watchset = {}
    for _, h in ipairs(watch) do watchset[h] = true end
    local index, seen = {}, {}
    for i = 0, size - 1 do
        local h = uint(read(D.hash, array:get_element(i), UNIT), U32)
        if seen[h] then error("duplicate unit hash") end
        seen[h] = true
        if watchset[h] then index[h] = i end
    end
    local absent = false
    for _, h in ipairs(watch) do
        if index[h] == nil then absent = true; break end
    end
    _stats.full_scans = _stats.full_scans + 1
    return { version = ver, size = size, index = index, absent = absent,
             scanned_at = (type(now) == "number" and now == now) and now or nil }
end

-- A cached scan is due for a refresh when the list changed, or when a watched hash
-- was absent and ABSENT_RESCAN_SECONDS passed (or the clock went backwards).
local function rescan_due(cache, ver, size, now)
    if cache == nil or cache.version ~= ver or cache.size ~= size then return true end
    if not cache.absent or type(now) ~= "number" or now ~= now then return false end
    local at = cache.scanned_at
    return at == nil or now < at or now - at >= ABSENT_RESCAN_SECONDS
end

-- Read StateBits for watched hashes at cached indices. Returns (bits_by_hash, moved).
local function read_watched(D, array, size, watch, index)
    local out = {}
    for _, h in ipairs(watch) do
        local i = index[h]
        if i ~= nil then
            if i >= size then return out, true end
            local unit = array:get_element(i)
            if uint(read(D.hash, unit, UNIT), U32) ~= h then return out, true end
            out[h] = uint(read(D.bits, unit, UNIT), U32)
        end
    end
    return out, false
end

-- One read of the watched hashes. `watch` must come from M.normalize_watch.
-- `read_sequence`: the observer snapshot sequence of this read (stamped on the
-- block). `now`: caller clock in seconds (only spaces absent-hash rescans).
function M.read(sdk, watch, read_sequence, now)
    watch = watch or {}
    _stats.reads = _stats.reads + 1
    local bits_by_hash, version = {}, nil
    local ok, err = pcall(function()
        local D = metadata(sdk)
        local manager = sdk.get_managed_singleton(MANAGER)
        local save = read(D.savedata, manager, MANAGER)
        local list = read(D.units, save, SAVE)
        local size = uint(read(D.size, list, LIST), I32)
        local ver = uint(read(D.version, list, LIST), I32)
        -- Refuse oversized sets rather than describing a prefix.
        if size > CAP then error("unit cap exceeded") end
        local array = read(D.items, list, LIST)
        receiver(array, ARRAY)
        if uint(array:get_size(), I32) < size then error("list size exceeds array capacity") end
        if rescan_due(_cache, ver, size, now) then
            _cache = nil
            _cache = scan(D, array, size, ver, watch, now)
        end
        local got, moved = read_watched(D, array, size, watch, _cache.index)
        if moved then
            _cache = nil
            _cache = scan(D, array, size, ver, watch, now)
            got, moved = read_watched(D, array, size, watch, _cache.index)
            if moved then error("unit hash moved during read") end
        end
        if read(D.savedata, manager, MANAGER) ~= save or read(D.units, save, SAVE) ~= list
            or read(D.items, list, LIST) ~= array or read(D.size, list, LIST) ~= size
            or read(D.version, list, LIST) ~= ver then error("collection changed during read") end
        bits_by_hash, version = got, ver
    end)
    if not ok then
        _cache = nil
        _stats.unknown = _stats.unknown + 1
        _stats.last_error = string.sub(tostring(err), 1, 256)
        return M.unknown_block(watch, read_sequence)
    end
    local block = new_block(true, version, read_sequence)
    for _, h in ipairs(watch) do
        block.units[#block.units + 1] = { hash = h, bits = bits_by_hash[h], __order = { "hash", "bits" } }
    end
    return block
end

return M
